#pragma once

#include "keel/ir/ir.hpp"

#include <cstdint>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace keel::codegen {

#if defined(KEEL_VERIFY_LLVM_IR)
inline constexpr bool kDefaultVerifyLlvm = true;
#else
inline constexpr bool kDefaultVerifyLlvm = false;
#endif

struct CodegenOptions {
    bool release_opt = false;  // Default track: fast debug O0 or release AOT O3.
    int opt_level = -1;        // Explicit O0, O2 or O3, or -1 to select the track above.
    // Debug-only CGU sharding. 0 selects the deterministic automatic count;
    // values >= 2 force an explicit shard count. Release and single-object
    // builds always compile the whole module at once.
    int cgu_count = 0;
    bool enable_cgu_cache = true;
    // Verifying the LLVM module is valuable for compiler tests, but dominates
    // -O0 incremental builds. Callers opt in via --verify-llvm; test targets
    // opt in by defining KEEL_VERIFY_LLVM_IR.
    bool verify_llvm = kDefaultVerifyLlvm;
};

struct CodegenTimings {
    double llvm_lower_us = 0;
    double llvm_codegen_us = 0;
};

// Source metadata carried by the optional Wave B KIR comment lines:
//   ; @file <id> "<path>"
//   ; @loc <file_id> <line> <column>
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
};

struct KirSourceLocationTable {
    std::vector<std::string> files;
    std::unordered_map<std::string, KirFunctionSourceLocations> functions;

    [[nodiscard]] const std::string* file(uint32_t id) const noexcept;
};

// Parses a KIR module. `locations` optionally receives the `@file` / `@loc`
// metadata emitted by Stage-1 under KEEL_KIR_LOCS=1.
[[nodiscard]] bool deserialize_kir_module(std::string_view text, sema::TypePool& types,
                                          ir::IrModule& module, std::string& error,
                                          KirSourceLocationTable* locations = nullptr);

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
                                            const std::string& split_dwarf_file = {});

    [[nodiscard]] static std::vector<std::string> bootstrap_link_libraries();
    [[nodiscard]] static std::string executable_directory();
    [[nodiscard]] static int run_executable(const std::string& path, std::string& error_out);

    [[nodiscard]] static bool link_executable(const std::string& obj_path,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {});
    [[nodiscard]] static bool link_executable(const std::vector<std::string>& obj_paths,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {});

    [[nodiscard]] const CodegenTimings& last_timings() const noexcept { return timings_; }

private:
    CodegenTimings timings_;
};

}  // namespace keel::codegen
