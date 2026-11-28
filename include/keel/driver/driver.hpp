#pragma once

#include "keel/build/options.hpp"

#include <cstdint>
#include <optional>
#include <string>
#include <utility>
#include <vector>

namespace keel::driver {

struct Options {
    enum class Command { Check, Build, Run, Test, Bench, Debug, Fmt, Init, EmitHeader, Bindgen, Doc, Lint, Inspect, Lsp };
    Command command = Command::Check;
    std::string input_path;
    std::string output_path = "a.out";
    bool output_specified = false;
    std::string c_header_path;
    bool syntax_only = false;
    bool json_diag = false;
    bool dump_ast = false;
    bool dump_ir = false;
    bool emit_llvm = false;
    bool fmt_check = false;
    bool emit_bmeta = false;
    std::string emit_mgr_graph;  // "", "json", "mermaid", "dot"
    bool eject_build = false;
    bool release_opt = false;
    build::LinkageMode linkage = build::LinkageMode::Auto;
    build::NativeLinker native_linker = build::NativeLinker::Lld;
    build::ReleaseSymbols release_symbols = build::ReleaseSymbols::None;
    int opt_level = -1;  // Defaults to O0 or O3 according to release_opt.
    bool wasm_debug = false;
    bool wasm_trace = false;
    std::string wasm_split_plan;
    bool apply_plan = false;
    bool dry_run = false;
    std::string keep_object;
    std::string obs_anchors;
    bool verify_perf_lock = false;
    std::string profile_metric;
    std::string wasm_static_manifest;
    std::string wasm_base_url;
    std::string init_mode = "bin";
    std::string target_triple;
    bool system_libs = false;
    bool shared_library = false;
    bool static_library = false;
    bool build_help = false;
    uint64_t bench_iterations = 10;
    uint64_t bench_warmup = 1;
    std::string bench_baseline;
    bool bench_pmu = false;
    std::string debug_symbols;
    std::optional<std::uint64_t> test_seed;
    bool test_sim = false;
    bool test_shrink = false;
    bool sanitize_quarantine = false;
    std::string track_alloc;
    std::vector<std::pair<std::string, std::string>> define_opts;
    std::vector<std::string> extra_libs;
};

int run_cli(int argc, char** argv);
int execute(const Options& opts);

}  // namespace keel::driver
