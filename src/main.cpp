#include "keel/ast.hpp"
#include "keel/diag.hpp"
#include "keel/lexer.hpp"
#include "keel/parser.hpp"
#include "keel/source.hpp"

#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <string_view>

namespace {

void print_usage(std::ostream& out) {
    out << "Usage: keelc check <file.keel> [--format=json] [--dump-ast]\n";
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 3 || std::string_view(argv[1]) != "check") {
        print_usage(std::cerr);
        return 2;
    }

    std::string path = argv[2];
    bool json_mode = false;
    bool dump = false;

    for (int i = 3; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--format=json") {
            json_mode = true;
        } else if (arg == "--dump-ast") {
            dump = true;
        } else {
            std::cerr << "unknown option: " << arg << "\n";
            print_usage(std::cerr);
            return 2;
        }
    }

    std::ifstream ifs(path);
    if (!ifs) {
        std::cerr << "error: cannot open file `" << path << "`\n";
        return 2;
    }
    std::ostringstream buf;
    buf << ifs.rdbuf();

    keel::SourceFile src(path, buf.str());
    keel::DiagEngine diag;
    keel::Lexer lexer(src, diag);
    auto tokens = lexer.tokenize();

    keel::AstContext ctx;
    keel::Parser parser(src, tokens, ctx, diag);
    auto file = parser.parse_file();

    if (dump) {
        keel::dump_ast(ctx, file, std::cout);
    }

    if (json_mode) {
        diag.emit_json(src, std::cout);
    } else if (diag.has_errors()) {
        diag.emit_human(src, std::cerr);
    }

    return diag.has_errors() ? 1 : 0;
}
