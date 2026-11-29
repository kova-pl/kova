#pragma once

#include "keel/build/options.hpp"

#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::build { class EphemeralProbeSpec; class PathVirtualizer; struct WasmTraceSymbols; }
namespace keel::ir { struct IrModule; }
namespace keel::kir { class TypePool; }

namespace keel::codegen {

#if defined(KEEL_VERIFY_LLVM_IR)
inline constexpr bool kDefaultVerifyLlvm = true;
#else
inline constexpr bool kDefaultVerifyLlvm = false;
#endif

// Tier 4 coroutine lowering selection. `Auto` keeps debug (-O0) builds on the
// stackful carrier and enables stackless lowering for -O2/-O3/-Os/-Oz/--release.
enum class CoroMode { Auto, Stackful, Stackless };

[[nodiscard]] std::string_view coro_mode_name(CoroMode mode) noexcept;
[[nodiscard]] std::optional<CoroMode> parse_coro_mode(std::string_view text) noexcept;
// Reads KEEL_CORO_MODE for `Auto` selection. Explicit CLI modes always win, so
// an inherited environment value can never silently override `--coro-mode`.
[[nodiscard]] CoroMode effective_coro_mode(CoroMode requested) noexcept;
// True when the effective mode lowers eligible spawn roots with LLVM
// switched-resume coroutines instead of 512 KiB carrier stacks.
[[nodiscard]] bool coro_mode_enables_stackless(CoroMode mode, int opt_level, bool release_opt) noexcept;

struct WasmChunkLinkage {
    std::string package;
    // A declaration in this chunk and its provider's logical import name.
    std::unordered_map<std::string, std::string> imports;
    std::unordered_set<std::string> exports;
    const std::unordered_map<std::string, std::string>* lazy_modules = nullptr;
    // Separate the Stage-1 standard-library ABI from bootstrap symbols in the same pack.
    bool stage1_abi = false;
};

// Contracts supplied by separately compiled KIR packages.
struct KirModuleContracts {
    std::unordered_set<std::string> private_traits;
    // KIR uses ATTR fn <name> may_suspend or no_suspend for both definitions and imports.
    std::unordered_map<std::string, bool> may_suspend;
    const WasmChunkLinkage* wasm_chunk = nullptr;
    // Compiler-emitted canonical specialization names keyed by KIR symbol.
    std::unordered_map<std::string, std::string> generic_specializations;
    // Public contract fingerprints for the frontend's layered WASM packages.
    std::unordered_map<std::string, std::string> wasm_package_contracts;
};

struct CoroFrameEvidence {
    std::string symbol;
    std::optional<uint64_t> frame_bytes;
    bool stackful_fallback = false;
    std::string generic_specialization;
};

struct ProbeArgument {
    unsigned index;
    std::optional<unsigned> field;
    bool is_signed;
};

struct EphemeralProbeOptions {
    std::string symbol;
    const build::EphemeralProbeSpec* spec;
    std::unordered_map<std::string, ProbeArgument> arguments;
};

using build::LinkageMode;

struct NativeDependencySource {
    std::string package;
    std::string lock_digest;
};

struct NativeDependencyLink {
    std::filesystem::path cache_root;
    // Loader display path -> resolved lockfile package.
    std::unordered_map<std::string, NativeDependencySource> sources;
    std::unordered_set<std::string> workspace_sources;
};

struct CodegenOptions {
    enum class ReleaseSymbols { None, LineTables };

    bool release_opt = false;  // Default track: fast debug O0 or release AOT O3.
    int opt_level = -1;        // Explicit O0, O2, O3, Os or Oz, or -1 to select the track above.
    // Debug-only CGU sharding. 0 selects the deterministic automatic count;
    // values >= 2 force an explicit shard count. Release and single-object
    // builds always compile the whole module at once.
    int cgu_count = 0;
    bool enable_cgu_cache = true;
    // Verifying the LLVM module is valuable for compiler tests, but dominates
    // -O0 incremental builds. Callers opt in via --verify-llvm; test targets
    // opt in by defining KEEL_VERIFY_LLVM_IR.
    bool verify_llvm = kDefaultVerifyLlvm;
    // Tier 4 coroutine lowering. Debug builds stay stackful under `Auto` so
    // incremental -O0 builds pay nothing for stackless analysis.
    CoroMode coro_mode = CoroMode::Auto;
    // Shared-library objects never emit the C `main` trampoline and hide every
    // non-exported definition from the dynamic symbol table.
    bool shared_library = false;
    // An empty triple selects the native program target.
    std::string target_triple{};
    bool wasm_debug = false;
    const KirModuleContracts* contracts = nullptr;
    ReleaseSymbols release_symbols = ReleaseSymbols::None;
    // Optional workspace and package mappings for line-table source paths.
    // Unmapped absolute sources are named by their basename.
    const build::PathVirtualizer* path_virtualizer = nullptr;
    build::WasmTraceSymbols* wasm_trace = nullptr;
    bool instrument_wasm_trace = false;
    std::vector<CoroFrameEvidence>* coro_frame_evidence = nullptr;
    const EphemeralProbeOptions* ephemeral_probe = nullptr;
    LinkageMode linkage = LinkageMode::Auto;
    std::vector<std::string> rpaths{};
    std::string shared_install_name{};
    bool use_mold = false;
    bool merge_package_archives = false;
    const NativeDependencyLink* native_dependencies = nullptr;
    const std::unordered_set<std::string>* native_dylib_symbols = nullptr;
    // Stage-1 supplies the C entry point when linking a Bridge executable.
    bool bridge_entry = false;
};

// Native KIR entry point for the self-hosted driver. Older C ABI entry points
// retain their default options so the checked-in bootstrap seed still works.
int64_t link_native_kir(const char* kir, const char* output, const char* object, bool self_link,
                        const char* libraries, bool retain_debug_object, const CodegenOptions& options);

// Legacy KIR lowering for an object whose C entry point is supplied by Stage-1.
int64_t compile_bridge_object(const char* kir, const char* object, int64_t opt,
                              bool verify_llvm, bool release, bool line_tables);

// Compile and cache standalone Wasm objects, then lend their paths and the
// staged output to the caller's linker. The caller owns the scratch vector.
int64_t link_wasm_kir(const char* kir, const char* output, const char* object, int64_t opt,
                      const char* target, bool debug, int64_t fields, int64_t context,
                      int64_t (*link)(int64_t context, int64_t first_field));

struct CodegenTimings {
    double llvm_lower_us = 0;
    double llvm_codegen_us = 0;
};

// Resolves the target-built archive in an installed or source build.
[[nodiscard]] std::string wasm_runtime_library(std::string_view target_triple);
[[nodiscard]] std::string wasm_runtime_pack(std::string_view target_triple,
                                            std::string_view pack, bool pic);
// Archive members are lazy. Explicitly root only the default-visibility runtime ABI.
[[nodiscard]] bool append_wasm_archive_exports(const std::string& path, std::vector<std::string>& libraries,
                                               std::string& error);
void append_wasm_runtime_libraries(std::string_view target_triple, std::vector<std::string>& libraries);
[[nodiscard]] std::optional<uint64_t> measure_gzip_size(std::string_view bytes);
[[nodiscard]] bool measure_wasm_trace_functions(const std::string& object, build::WasmTraceSymbols& symbols,
                                                 std::string& error);
[[nodiscard]] bool infer_wasm_chunk_effects(const ir::IrModule& program, std::string_view target,
                                          KirModuleContracts& contracts, std::string& error);

// Source metadata carried by the optional Wave B KIR comment lines:
//   ; @file <id> "<path>"
//   ; @loc <file_id> <line> <column>
// A public function's declaration location carries a trailing `pub` marker.
// Other `;` comment lines are ignored. The table stays separate from the
// frozen IrModule/IrFunction layout so existing KIR remains bit-compatible.
struct KirSourceLocation {
    uint32_t file_id = 0;
    uint32_t line = 0;
    uint32_t column = 0;
};

struct KirFunctionSourceLocations {
    std::string file;
    KirSourceLocation first{};
    std::vector<KirSourceLocation> instructions;
    bool is_pub = false;
};

struct KirSourceLocationTable {
    std::vector<std::string> files;
    std::unordered_map<std::string, KirFunctionSourceLocations> functions;

    [[nodiscard]] const std::string* file(uint32_t id) const noexcept;
};

// Parses a KIR module. `locations` optionally receives the `@file` / `@loc`
// metadata emitted by Stage-1 under KEEL_KIR_LOCS=1.
[[nodiscard]] bool deserialize_kir_module(std::string_view text, kir::TypePool& types,
                                          ir::IrModule& module, std::string& error,
                                          KirSourceLocationTable* locations = nullptr,
                                          KirModuleContracts* contracts = nullptr);

class LlvmBackend {
public:
    [[nodiscard]] bool emit_llvm_ir(const ir::IrModule& mod,
                                    std::string& ir_out,
                                    std::string& error_out,
                                    const CodegenOptions& opts = {},
                                    const KirSourceLocationTable* locations = nullptr);

    [[nodiscard]] bool compile_object(const ir::IrModule& mod,
                                      const std::string& obj_path,
                                      std::string& error_out,
                                      const CodegenOptions& opts = {},
                                      const KirSourceLocationTable* locations = nullptr);

    [[nodiscard]] bool compile_object_shard(const ir::IrModule& mod,
                                            const std::string& obj_path,
                                            std::string& error_out,
                                            const CodegenOptions& opts,
                                            int shard_index,
                                            int shard_count,
                                            const KirSourceLocationTable* locations = nullptr,
                                            const std::string& split_dwarf_file = {},
                                            const std::string& split_dwarf_output = {});

    [[nodiscard]] static std::vector<std::string> bootstrap_link_libraries();
    [[nodiscard]] static std::string executable_directory();
    [[nodiscard]] static std::string shared_runtime_library();
    [[nodiscard]] static std::string shared_library_suffix();
    [[nodiscard]] static bool wants_dynamic_runtime(const CodegenOptions& opts) noexcept;
    [[nodiscard]] static int run_executable(const std::string& path, std::string& error_out);

    // Optimized executables link automatic crash capture when line tables
    // are selected or KEEL_CRASH_OUT is set during linking.
    [[nodiscard]] static bool archive_objects(const std::vector<std::string>& objects,
                                              const std::string& output, std::string& error);
    [[nodiscard]] static bool link_executable(const std::string& obj_path,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {},
                                              const CodegenOptions& opts = {});
    [[nodiscard]] static bool link_executable(const std::vector<std::string>& obj_paths,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {},
                                              const CodegenOptions& opts = {});
    [[nodiscard]] static bool link_shared_library(const std::string& obj_path,
                                                  const std::string& lib_path,
                                                  std::string& error_out,
                                                  const std::vector<std::string>& extra_libs = {});
    [[nodiscard]] static bool link_shared_library(const std::vector<std::string>& obj_paths,
                                                  const std::string& lib_path,
                                                  std::string& error_out,
                                                  const std::vector<std::string>& extra_libs = {});

    [[nodiscard]] static bool link_shared_library(const std::string& obj_path,
                                                  const std::string& lib_path,
                                                  std::string& error_out,
                                                  const std::vector<std::string>& extra_libs,
                                                  const CodegenOptions& opts);
    [[nodiscard]] static bool link_shared_library(const std::vector<std::string>& obj_paths,
                                                  const std::string& lib_path,
                                                  std::string& error_out,
                                                  const std::vector<std::string>& extra_libs,
                                                  const CodegenOptions& opts);

    [[nodiscard]] static bool link_wasm(const std::vector<std::string>& obj_paths,
                                        const std::string& out_path, std::string& error_out,
                                        const CodegenOptions& opts,
                                        const std::vector<std::string>& extra_libs = {});

    [[nodiscard]] const CodegenTimings& last_timings() const noexcept { return timings_; }

private:
    CodegenTimings timings_;
};

}  // namespace keel::codegen
