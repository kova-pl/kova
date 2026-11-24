#include "keel/codegen/llvm_backend.hpp"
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

std::string compile_and_run_keel(const std::string& path, const std::string& name, int& rc_out) {
    keel::SourceFile src(path, read_file(path));
    keel::DiagEngine diag;

    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ast;
    keel::Parser parser(src, toks, ast, diag);
    auto file = parser.parse_file();
    if (diag.has_errors()) diag.emit_human(src, std::cerr);
    check(!diag.has_errors(), ("parse should succeed: " + name).c_str());

    keel::sema::Checker checker(ast, diag);
    auto sema_res = checker.check(file);
    if (diag.has_errors()) diag.emit_human(src, std::cerr);
    check(!diag.has_errors(), ("sema should succeed: " + name).c_str());

    keel::ir::Lowerer lowerer(ast, sema_res);
    auto ir_mod = lowerer.lower(file);

    keel::codegen::LlvmBackend backend;
    std::string llvm_ir, err;
    check(backend.emit_llvm_ir(ir_mod, llvm_ir, err), ("LLVM IR verification failed: " + name + " " + err).c_str());
    check(llvm_ir.find("define ") != std::string::npos, ("LLVM IR should contain function definitions: " + name).c_str());

    namespace fs = std::filesystem;
    const std::string obj = (fs::current_path() / (".keelc_test_" + name + ".o")).string();
    const std::string bin = (fs::current_path() / (".keelc_test_" + name)).string();

    const bool ok_obj = backend.compile_object(ir_mod, obj, err);
    if (!ok_obj) std::cerr << "LLVM compile_object error: " << err << "\n";
    check(ok_obj, ("LLVM compile_object should succeed: " + name).c_str());

    const bool ok_link = ok_obj && keel::codegen::LlvmBackend::link_executable(obj, bin, err);
    if (!ok_link) std::cerr << "link_executable error: " << err << "\n";
    check(ok_link, ("link_executable should succeed: " + name).c_str());

    std::error_code ec;
    fs::remove(obj, ec);

    std::string stdout_text;
    if (ok_link) {
        stdout_text = run_and_capture("\"" + bin + "\"", rc_out);
        fs::remove(bin, ec);
    } else {
        rc_out = -1;
    }
    return stdout_text;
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

void test_hello_world_llvm() {
    int rc = -1;
    const std::string out = compile_and_run_keel(
        std::string(KEELC_EXAMPLE_DIR) + "/hello.keel", "hello", rc);
    check(rc == 0, "hello.keel native binary should exit 0");
    check(out.find("Hello, World!") != std::string::npos, "hello.keel should output Hello, World!");
}

void test_order_demo_llvm() {
    int rc = -1;
    const std::string out = compile_and_run_keel(
        std::string(KEELC_EXAMPLE_DIR) + "/order_demo.keel", "order_demo", rc);
    check(rc == 0, "order_demo.keel native binary should exit 0");
    check(out.find("VIP total: 130") != std::string::npos, "expected VIP total: 130");
    check(out.find("sum(1..=5): 15") != std::string::npos, "expected sum(1..=5): 15");
    const auto pos1 = out.find("[defer] 1. flush audit log");
    const auto pos2 = out.find("[defer] 2. release request arena");
    check(pos1 != std::string::npos && pos2 != std::string::npos && pos1 < pos2,
          "defer statements must execute in LIFO order");
}

void test_full_features_demo_llvm() {
    int rc = -1;
    const std::string out = compile_and_run_keel(
        std::string(KEELC_EXAMPLE_DIR) + "/full_features_demo.keel", "full_features", rc);
    check(rc == 0, "full_features_demo.keel native binary should exit 0");
    check(out.find("generic pair: keel") != std::string::npos, "expected generic pair output");
    check(out.find("order total with context: 112") != std::string::npos, "expected context total 112");
    check(out.find("matched OrderErr.NotFound payload: 404") != std::string::npos, "expected match payload 404");
    check(out.find("=== All LLVM 23 Features Passed ===") != std::string::npos, "expected final pass banner");
}

}  // namespace

int main() {
    test_sema_rejects_unhandled_result_and_immutable_assign();
    test_hello_world_llvm();
    test_order_demo_llvm();
    test_full_features_demo_llvm();

    if (g_failed == 0) {
        std::cout << "All keelc LLVM 23 pipeline tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " LLVM pipeline test(s) failed.\n";
    return 1;
}
