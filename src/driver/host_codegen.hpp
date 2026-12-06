#pragma once

#include "keel/build/wasm_split.hpp"
#include "keel/driver/stage1_bridge.hpp"

#include <cstdint>
#include <filesystem>
#include <functional>
#include <map>
#include <optional>
#include <string>
#include <string_view>

extern "C" uint64_t keel_monotonic_now_ns(void);

namespace keel::driver {

struct ProjectImportContext {
    std::string root;
    bool x_dependency = false;
};

struct Options {
    enum class Command { Check, Build };
    Command command = Command::Check;
    std::string input_path;
    std::string output_path;
    bool output_specified = false;
    bool json_diag = false;
    bool release_opt = false;
    int opt_level = -1;
    bool wasm_debug = false;
    bool wasm_trace = false;
    std::string keep_object;
    std::string obs_anchors;
    bool verify_perf_lock = false;
    std::string profile_metric;
    std::string wasm_static_manifest;
    std::string wasm_base_url;
    std::string target_triple;
    uint64_t bench_iterations = 10;
    uint64_t bench_warmup = 1;
    std::string bench_baseline;
    bool bench_pmu = false;
    std::string debug_symbols;
    std::vector<std::string> extra_libs;
};

int64_t run_probe_program(const char* executable, int64_t args_start, const char* working_directory);

namespace host_detail {

namespace fs = std::filesystem;

inline constexpr std::string_view wasm_core_package = "std.internal.rt";

class ScratchDirectory {
public:
    ScratchDirectory(const fs::path& parent, std::string_view prefix);
    ScratchDirectory(const ScratchDirectory&) = delete;
    ScratchDirectory& operator=(const ScratchDirectory&) = delete;
    ~ScratchDirectory();

    fs::path path;
};

struct WasmBaseInputs {
    std::string target;
    std::string abi;
    std::string core;
    bool modular = false;
    std::map<std::string, std::string> archives;
    std::map<std::string, build::WasmPackage> standard;

    explicit WasmBaseInputs(std::string_view triple);
    build::WasmPackage runtime(std::string_view name) const;
    const build::WasmPackage& standard_package(const std::string& name);
    void add_standard(const std::string& name, std::map<std::string, build::WasmPackage>& inputs);
};

struct WasmSplitBuild {
    fs::path root;
    build::WasmSplitPlan plan;
    build::WasmTraceSymbols symbols;
    build::WasmSplitValidation validation;
    build::WasmSplitSourceVerifier verify_sources;
    bool apply = false;
};

std::optional<std::string_view> canonical_coro_mode(std::string_view name);
std::string backend_executable_directory();
std::optional<uint64_t> wasm_gzip_size(std::string_view bytes);

std::string read_wasm_input(const fs::path& path);
std::string read_binary_file(const fs::path& path, uint64_t limit);
bool write_atomic(const fs::path& path, std::string_view bytes);
std::string build_opt_name(int level);

fs::path wasm_standard_source(std::string_view name);
std::string_view wasm_helper_pack(std::string_view name);
bool wasm_gc_method(std::string_view name);
std::string wasm_stage1_compiler();
fs::path wasm_project_root(std::string_view input, const ProjectImportContext& project);
std::string trace_source_path(const fs::path& path, const fs::path& root);
void apply_wasm_split_layout(build::WasmChunkPlan& chunks, const WasmSplitBuild& split);
int finish_wasm_split(const build::WasmChunkPlan& chunks, const fs::path& destination, const WasmSplitBuild& split);
void populate_trace_layout(build::WasmTraceSymbols& symbols, const build::WasmChunkPlan& plan);
void measure_trace_layout(build::WasmTraceSymbols& symbols, const build::WasmChunkPlan& plan, const fs::path& destination);

void emit_wasm_chunks(const build::WasmChunkPlan& plan, const fs::path& destination, const fs::path& root,
                      const build::WasmChunkCompiler& compile, bool app_only = false,
                      build::WasmStaticManifest* manifest = nullptr);
bool link_wasm_base_chunk(const WasmBaseInputs& base, const build::WasmChunkPlan& plan,
                          const build::WasmChunk& chunk, const ScratchDirectory& scratch,
                          std::string& bytes, std::string& error);
int execute_wasm_stage1(const Options& opts, const SourceOverlay* overlay, const ProjectImportContext& project,
                        std::string_view kir, const WasmSplitBuild* split, std::string_view snapshot_json);

int link_observed_kir(const Options& options, const ProjectImportContext& project,
                      const char* kir, const char* output, const char* keep_object, const char* libraries,
                      bool self_link, bool release_symbols, std::string_view snapshot_json);

using RunProbeProgram = std::function<int64_t(const std::string&, const std::string&, const std::string&)>;
int64_t run_probe_kir(const ProjectImportContext& project,
                      std::size_t input_count, const char* input, const char* kir, const char* text,
                      const char* libraries, const std::string& compiler, std::string_view coro_mode,
                      const RunProbeProgram& run, std::string_view snapshot_json);

}  // namespace host_detail
}  // namespace keel::driver
