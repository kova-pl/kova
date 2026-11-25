#pragma once

#include <string>

namespace keel::driver {

struct Options {
    enum class Command { Check, Build, Run, Fmt, Init };
    Command command = Command::Check;
    std::string input_path;
    std::string output_path = "a.out";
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
    std::string init_mode = "bin";
};

int run_cli(int argc, char** argv);
int execute(const Options& opts);

}  // namespace keel::driver
