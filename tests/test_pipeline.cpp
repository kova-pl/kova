#include "keel/codegen/c_backend.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/checker.hpp"

#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>

namespace {

int g_failed = 0;

void check(bool cond, const char* msg) {
    if (!cond) {
        std::cerr << "[FAIL] " << msg << "\n";
        ++g_failed;
    }
}

std::string read_file(const std::string& path) {
    std::ifstream ifs(path);
    std::ostringstream ss;
    ss << ifs.rdbuf();
    return ss.str();
}

std::string run_and_capture(const std::string& cmd, int& exit_code) {
    std::string out;
    FILE* pipe = popen(cmd.c_str(), "r");
    if (!pipe) {
        exit_code = -1;
        return out;
    }
    char buf[256];
    while (fgets(buf, sizeof(buf), pipe) != nullptr) {
        out += buf;
    }
    exit_code = pclose(pipe);
    return out;
}

void test_sema_rejects_unhandled_result_and_immutable_assign() {
    const std::string path = std::string(KEELC_FIXTURE_DIR) + "/fail/unhandled_result.keel";
    keel::SourceFile src(path, read_file(path));
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();
    check(!diag.has_errors(), "unhandled_result.keel should parse cleanly");

    keel::sema::Checker checker(ast, diag);
    (void)checker.check(file);

    check(diag.has_errors(), "sema should reject unhandled Result and immutable assignment");
    bool has_e0203 = false;
    bool has_e0204 = false;
    for (const auto& d : diag.diagnostics()) {
        if (d.code == "E0203") has_e0203 = true;
        if (d.code == "E0204") has_e0204 = true;
    }
    check(has_e0203, "expected E0203 (cannot assign to immutable binding)");
    check(has_e0204, "expected E0204 (unhandled Result)");
}

void test_end_to_end_native_demo() {
    const std::string path = std::string(KEELC_EXAMPLE_DIR) + "/order_demo.keel";
    keel::SourceFile src(path, read_file(path));
    keel::DiagEngine diag;

    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();
    if (diag.has_errors()) diag.emit_human(src, std::cerr);
    check(!diag.has_errors(), "order_demo.keel should parse cleanly");

    keel::sema::Checker checker(ast, diag);
    auto sema_res = checker.check(file);
    if (diag.has_errors()) diag.emit_human(src, std::cerr);
    check(!diag.has_errors(), "order_demo.keel should pass sema");

    keel::ir::Lowerer lowerer(ast, sema_res);
    auto ir_mod = lowerer.lower(file);
    std::ostringstream ir_dump;
    keel::ir::dump_ir(ir_mod, ir_dump);
    check(ir_dump.str().find("fn checkout") != std::string::npos, "IR dump should contain fn checkout");

    keel::codegen::CBackend backend;
    std::string c_src = backend.emit_c(ir_mod);

    namespace fs = std::filesystem;
    const std::string bin = (fs::current_path() / ".keelc_test_order_demo").string();
    std::string err;
    const bool compiled = keel::codegen::CBackend::compile_native(c_src, bin, err);
    if (!compiled) std::cerr << "compile error: " << err << "\n";
    check(compiled, "order_demo.keel should compile to native binary");

    if (compiled) {
        int rc = 0;
        std::string stdout_text = run_and_capture("\"" + bin + "\"", rc);
        std::error_code ec;
        fs::remove(bin, ec);

        check(rc == 0, "native order_demo binary should exit with 0");
        check(stdout_text.find("VIP total: 130") != std::string::npos, "expected VIP total: 130");
        check(stdout_text.find("sum(1..=5): 15") != std::string::npos, "expected sum(1..=5): 15");
        // Verify LIFO defer execution order: "[defer] 1." must appear before "[defer] 2."
        const auto pos1 = stdout_text.find("[defer] 1. flush audit log");
        const auto pos2 = stdout_text.find("[defer] 2. release request arena");
        check(pos1 != std::string::npos && pos2 != std::string::npos && pos1 < pos2,
              "defer statements must execute in LIFO order");
    }
}

}  // namespace

int main() {
    test_sema_rejects_unhandled_result_and_immutable_assign();
    test_end_to_end_native_demo();

    if (g_failed == 0) {
        std::cout << "All keelc pipeline (sema + ir + native codegen) tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " pipeline test(s) failed.\n";
    return 1;
}
