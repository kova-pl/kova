#pragma once

#include <cstdint>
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
    int opt_level = -1;  // Defaults to O0 or O3 according to release_opt.
    bool wasm_debug = false;
    std::string wasm_static_manifest;
    std::string wasm_base_url;
    std::string init_mode = "bin";
    std::string target_triple = "x86_64-linux-gnu";
    bool system_libs = false;
    bool shared_library = false;
    bool build_help = false;
    uint64_t bench_iterations = 10;
    uint64_t bench_warmup = 1;
    std::string bench_baseline;
    bool bench_pmu = false;
    std::string debug_symbols;
    std::uint64_t test_seed = 42;
    std::vector<std::pair<std::string, std::string>> define_opts;
    std::vector<std::string> extra_libs;
};

int run_cli(int argc, char** argv);
int execute(const Options& opts);

}  // namespace keel::driver
