#include "keel/driver/driver.hpp"

#include "keel/codegen/llvm_backend.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/checker.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string_view>

namespace keel::driver {
namespace {

void print_usage(std::ostream& out) {
    out << "Usage:\n"
        << "  keelc check <file.keel> [--syntax-only] [--format=json] [--dump-ast] [--dump-ir] [--emit-llvm]\n"
        << "  keelc build <file.keel> [-o <output>] [--emit-llvm] [--dump-ir]\n"
        << "  keelc run   <file.keel> [--emit-llvm] [--dump-ir]\n";
}

}  // namespace

int run_cli(int argc, char** argv) {
    if (argc < 3) {
        print_usage(std::cerr);
        return 2;
    }

    Options opts;
    const std::string_view sub = argv[1];
    if (sub == "check") {
        opts.command = Options::Command::Check;
    } else if (sub == "build") {
        opts.command = Options::Command::Build;
    } else if (sub == "run") {
        opts.command = Options::Command::Run;
    } else {
        std::cerr << "unknown command: " << sub << "\n";
        print_usage(std::cerr);
        return 2;
    }

    opts.input_path = argv[2];
    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--syntax-only") {
            opts.syntax_only = true;
        } else if (arg == "--format=json") {
            opts.json_diag = true;
        } else if (arg == "--dump-ast") {
            opts.dump_ast = true;
        } else if (arg == "--dump-ir") {
            opts.dump_ir = true;
        } else if (arg == "--emit-llvm") {
            opts.emit_llvm = true;
        } else if (arg == "-o" && i + 1 < argc) {
            opts.output_path = argv[++i];
        } else {
            std::cerr << "unknown option: " << arg << "\n";
            print_usage(std::cerr);
            return 2;
        }
    }
    return execute(opts);
}

int execute(const Options& opts) {
    std::ifstream ifs(opts.input_path);
    if (!ifs) {
        std::cerr << "error: cannot open file `" << opts.input_path << "`\n";
        return 2;
    }
    std::ostringstream buf;
    buf << ifs.rdbuf();

    SourceFile src(opts.input_path, buf.str());
    DiagEngine diag;

    // 1. Frontend: Lexer + Parser
    Lexer lexer(src, diag);
    auto tokens = lexer.tokenize();
    AstContext ast;
    Parser parser(src, tokens, ast, diag);
    auto file = parser.parse_file();

    if (opts.dump_ast) {
        dump_ast(ast, file, std::cout);
    }

    if (diag.has_errors() || opts.syntax_only) {
        if (opts.json_diag) diag.emit_json(src, std::cout);
        else if (diag.has_errors()) diag.emit_human(src, std::cerr);
        return diag.has_errors() ? 1 : 0;
    }

    // 2. Sema: Name Resolution, Generics Monomorphization & Type Checking
    sema::Checker checker(ast, diag);
    auto sema_res = checker.check(file);

    if (diag.has_errors()) {
        if (opts.json_diag) diag.emit_json(src, std::cout);
        else diag.emit_human(src, std::cerr);
        return 1;
    }

    // 3. IR Lowering (LIFO defer + context pop cleanups, error union widening)
    ir::Lowerer lowerer(ast, sema_res);
    auto ir_mod = lowerer.lower(file);

    if (opts.dump_ir) {
        ir::dump_ir(ir_mod, std::cout);
    }

    // 4. LLVM 23 Backend
    codegen::LlvmBackend backend;
    if (opts.emit_llvm) {
        std::string llvm_ir;
        std::string err;
        if (!backend.emit_llvm_ir(ir_mod, llvm_ir, err)) {
            std::cerr << "error[E0300]: " << err << "\n";
            return 1;
        }
        std::cout << llvm_ir;
    }

    if (opts.command == Options::Command::Check) {
        if (opts.json_diag) diag.emit_json(src, std::cout);
        return 0;
    }

    namespace fs = std::filesystem;
    const fs::path obj_path = fs::current_path() / ".keelc_stage0.o";
    std::string err;
    if (!backend.compile_object(ir_mod, obj_path.string(), err)) {
        std::cerr << "error[E0301]: " << err << "\n";
        return 1;
    }

    std::string bin_path = opts.output_path;
    bool temp_bin = false;
    if (opts.command == Options::Command::Run) {
        bin_path = (fs::current_path() / ".keelc_run_bin").string();
        temp_bin = true;
    }

    const bool linked = codegen::LlvmBackend::link_executable(obj_path.string(), bin_path, err);
    std::error_code ec;
    fs::remove(obj_path, ec);
    if (!linked) {
        std::cerr << "error[E0302]: " << err << "\n";
        return 1;
    }

    if (opts.command == Options::Command::Run) {
        const std::string run_cmd = "\"" + bin_path + "\"";
        const int rc = std::system(run_cmd.c_str());
        if (temp_bin) fs::remove(bin_path, ec);
        return rc == 0 ? 0 : 1;
    }
    return 0;
}

}  // namespace keel::driver
