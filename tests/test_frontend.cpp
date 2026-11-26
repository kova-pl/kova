#include "keel/frontend/ast.hpp"
#include "keel/common/diag.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/common/source.hpp"

#include <algorithm>
#include <cstdlib>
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

std::string format_source(const keel::SourceFile& source) {
    keel::DiagEngine diagnostics;
    auto output = keel::Formatter::format(source, diagnostics);
    if (!output) diagnostics.emit_human(source, std::cerr);
    check(output.has_value(), "formatter should produce valid output");
    return output.value_or("");
}

std::string read_file(const std::string& path) {
    std::ifstream ifs(path);
    std::ostringstream ss;
    ss << ifs.rdbuf();
    return ss.str();
}

void test_lexer_asi_and_comments() {
    const std::string code =
        "/* outer /* nested */ still comment */\n"
        "let x = foo()\n"
        "  .bar()\n"
        "  orelse 42\n"
        "return x\n";
    keel::SourceFile src("inline.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();

    check(!diag.has_errors(), "nested comment & ASI should lex without errors");

    int synthetic_semis = 0;
    for (const auto& t : toks) {
        if (t.kind == keel::TokenKind::Semi && t.is_synthetic_semi()) {
            ++synthetic_semis;
        }
    }
    // Line 1 (`foo()` followed by `.bar()`) & Line 2 (`.bar()` followed by `orelse`) MUST NOT insert ASI semi.
    // Line 3 (`orelse 42`) and Line 4 (`return x`) SHOULD insert ASI semi.
    check(synthetic_semis == 2, "ASI should insert exactly 2 synthetic semicolons");
}

void test_pratt_precedence() {
    const std::string code =
        "fn calc(a: i64, b: i64) -> i64 {\n"
        "    return a + b * 2 == 10 && true || false\n"
        "}\n";
    keel::SourceFile src("pratt.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ctx;
    keel::Parser parser(src, toks, ctx, diag);
    auto file = parser.parse_file();

    check(!diag.has_errors(), "Pratt expression should parse cleanly");
    check(file.decls.size() == 1, "expected 1 fn decl");

    std::ostringstream dump;
    keel::dump_ast(ctx, file, dump);
    const std::string out = dump.str();
    // Top-level binary op in return should be `||`
    check(out.find("(bin ||") != std::string::npos, "Pratt top operator should be ||");
    check(out.find("(bin &&") != std::string::npos, "Pratt should parse && under ||");
    check(out.find("(bin *") != std::string::npos, "Pratt should parse * with tighter binding");
}

void test_fixture_pass(const std::string& rel_path, size_t expected_decls) {
    const std::string full = std::string(KEELC_FIXTURE_DIR) + "/" + rel_path;
    keel::SourceFile src(full, read_file(full));
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ctx;
    keel::Parser parser(src, toks, ctx, diag);
    auto file = parser.parse_file();

    if (diag.has_errors()) {
        diag.emit_human(src, std::cerr);
    }
    check(!diag.has_errors(), ("fixture should pass: " + rel_path).c_str());
    check(file.decls.size() == expected_decls, ("unexpected decl count in " + rel_path).c_str());
}

void test_fixture_fail_and_json() {
    const std::string full = std::string(KEELC_FIXTURE_DIR) + "/fail/bad_syntax.keel";
    keel::SourceFile src(full, read_file(full));
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ctx;
    keel::Parser parser(src, toks, ctx, diag);
    auto file = parser.parse_file();

    check(diag.has_errors(), "bad_syntax.keel should report errors");
    check(diag.error_count() >= 2, "parser should recover and report multiple errors");
    check(!file.decls.empty(), "parser should still recover valid declarations");

    std::ostringstream json;
    diag.emit_json(src, json);
    const std::string j = json.str();
    check(j.find("\"diagnostics\"") != std::string::npos, "JSON output should include diagnostics key");
    check(j.find("\"code\": \"E01") != std::string::npos, "JSON output should include parser error code");
}

}  // namespace

void test_v01_grammar_and_fmt() {
    const std::string code =
        "//! Module doc\n"
        "/// Function doc\n"
        "pub fn settle(move x: i64, mut y: i64) -> i64 {\n"
        "  let (a, b) = pair(uid: x, mut y)\n"
        "  return match a {\n"
        "    .Pending => 0,\n"
        "    _ if b > 0 => b,\n"
        "    _ => 1,\n"
        "  }\n"
        "}\n";
    keel::SourceFile src("v01.keel", code);
    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    auto toks = lex.tokenize();
    keel::AstContext ctx;
    keel::Parser parser(src, toks, ctx, diag);
    auto file = parser.parse_file();

    check(!diag.has_errors(), "typed fn, move param, named args, tuple let, match guard should parse");
    check(file.module_docs.size() == 1, "expected 1 module doc comment");
    check(file.decls.size() == 1 && !ctx.decls.get(file.decls[0].index).doc_comment.empty(),
          "expected decl doc comment preserved");

    std::string fmt1 = format_source(src);
    keel::SourceFile src2("v01.keel", fmt1);
    std::string fmt2 = format_source(src2);
    check(fmt1 == fmt2, "keel fmt must be idempotent");
    check(fmt1.find("    let (a, b)") != std::string::npos, "keel fmt should normalize to 4-space indentation");
}


void test_formatter_token_spacing_and_comments() {
    const std::string messy =
        "fn calc(a:i64,b:i64)->i64{\n"
        "let x=a==b // trailing comment\n"
        "return a\n"
        "}\n";
    keel::SourceFile s1("messy.keel", messy);
    std::string f1 = format_source(s1);
    check(f1.find("fn calc(a: i64, b: i64) -> i64 {") != std::string::npos, "formatter normalizes colon, comma, brace");
    check(f1.find("    let x = a == b // trailing comment") != std::string::npos, "formatter normalizes ops & preserves comment");
    keel::SourceFile s2("messy.keel", f1);
    check(format_source(s2) == f1, "formatter is strictly idempotent on messy input");
}

void test_formatter_corpus_and_asi() {
    const keel::SourceFile source("formatter.keel", R"KEEL(//! module documentation
/// declaration documentation
fn render(x:i64)->String{
let quoted="\\\"//" /* comment with { */
let ch='"' // comment with }
let value=f"{{ \" }} { f"{x}" }"
return
value
}

)KEEL");
    const auto formatted = format_source(source);
    check(formatted.find("return\n    value") != std::string::npos, "formatter preserves a return ASI boundary");
    check(formatted.find(R"KEEL(f"{{ \" }} { f"{x}" }")KEEL") != std::string::npos,
          "formatter preserves nested template spelling and escapes");
    check(format_source({source.path(), formatted}) == formatted, "formatter preserves comments and ASI idempotently");

    const auto root = std::filesystem::path(KEELC_FIXTURE_DIR).parent_path();
    for (const auto* dir : {"examples", "std", "stage1"}) {
        for (const auto& entry : std::filesystem::recursive_directory_iterator(root / dir)) {
            if (!entry.is_regular_file() || entry.path().extension() != ".keel") continue;
            const auto relative = std::filesystem::relative(entry.path(), root).generic_string();
            // The C++ frontend intentionally tracks the v0.1 grammar. Wave 2
            // stdlib sources are formatted and checked by canonical Stage 1 in
            // scripts/verify_stage1_parity.sh.
            if (relative == "std/collections/collections.keel" ||
                relative == "std/fs/fs.keel" ||
                relative == "std/http/http.keel" ||
                relative == "std/json/json.keel") {
                continue;
            }
            const auto path = entry.path().string();
            const auto once = format_source({path, read_file(path)});
            check(format_source({path, once}) == once, ("idempotent formatting for " + path).c_str());
        }
    }
}

void test_formatter_milestone_syntax() {
    const keel::SourceFile source("milestone-format.keel", R"(
struct Fixed[T,const N: usize]{items:[N] T}
gen fn read(ch:Channel)->yield i64{
yield select{recv(ch)=>| value |{value catch | _ |0},tick(0)=>1,}
}
)");
    const auto formatted = format_source(source);
    check(formatted.find("items: [N]T") != std::string::npos, "fmt normalizes fixed-width array type syntax");
    check(formatted.find("recv(ch) => |value|") != std::string::npos, "fmt preserves a select receive binder");
    check(formatted.find("catch |_| 0") != std::string::npos, "fmt preserves a catch binder");
    check(format_source({source.path(), formatted}) == formatted, "milestone syntax formats idempotently");
}

void test_wave1_syntax() {
    const keel::SourceFile src("wave1.keel", R"(
pub const ID: Key[i64] = Key[i64] {}
let OTHER: Key[i64] = Key[i64] {}
@unique struct Token { id: i64 }
@domain_entry
fn entry(mgr: ArenaMgr, f: @pure @no_alloc @no_suspend fn(ref Token) -> i64) -> ref Token {
    return new(mgr) Token { id: 1 }
}
fn omitted() {}
)");
    keel::DiagEngine diag;
    auto tokens = keel::Lexer(src, diag).tokenize();
    keel::AstContext ast;
    auto file = keel::Parser(src, tokens, ast, diag).parse_file();
    check(!diag.has_errors(), "Wave 1 declarations and placement syntax parse");
    check(file.decls.size() == 5, "expected two globals, a struct and two functions");
    std::ostringstream dump;
    keel::dump_ast(ast, file, dump);
    check(dump.str().find("(fn entry -> ref Token") != std::string::npos, "ref return is a dedicated type");
    check(dump.str().find("(new\n") != std::string::npos, "placement is a dedicated allocation expression");

    const keel::SourceFile unformatted("fmt_wave.keel",
        "@no_suspend fn allocate(mgr: ArenaMgr)->ref Token { return new (mgr) Token{id:1} }");
    const auto formatted = format_source(unformatted);
    check(formatted.find("-> ref Token { return new(mgr) Token {") != std::string::npos,
          "formatter preserves annotation and canonical reference placement");

    const keel::SourceFile retired("retired.keel", R"(
@value struct A {}
@context_value struct B {}
@may_suspend fn suspend() {}
fn old() i64 {}
extern "c" fn c_old() void
trait Tr { fn m(self) i64 }
impl Tr for A { fn m(self) i64 {} }
type Callback = fn() i64
)");
    keel::DiagEngine errors;
    auto old_tokens = keel::Lexer(retired, errors).tokenize();
    keel::AstContext old_ast;
    (void)keel::Parser(retired, old_tokens, old_ast, errors).parse_file();
    int arrows = 0;
    bool value = false, context = false, suspend = false;
    for (const auto& error : errors.diagnostics()) {
        arrows += error.code == "E0701";
        value |= error.code == "E0700";
        context |= error.code == "E0702";
        suspend |= error.code == "E0725";
    }
    check(arrows == 5, "all five arrowless return positions diagnose E0701");
    check(value && context && suspend, "retired annotations diagnose their migration codes");
}

void test_template_scanner() {
    const keel::SourceFile valid("templates.keel", R"keel(fn demo() {
        let x = f"{{{f"{1:X}"}:?}}"
        let y = sql"select {1}"
        let z = cmd"git -C {"dir"} status"
        log"count={1}"
    })keel");
    keel::DiagEngine diag;
    keel::AstContext ast;
    auto tokens = keel::Lexer(valid, diag).tokenize();
    (void)keel::Parser(valid, tokens, ast, diag).parse_file();
    check(!diag.has_errors(), "nested templates share the same hole scanner");
    check(std::ranges::count(tokens, keel::TokenKind::TemplateHole, &keel::Token::kind) == 5,
        "lexer emits interpolation holes for every template tag");

    for (const auto& [literal, code] : std::vector<std::pair<std::string, std::string>>{
             {R"(f"stray }")", "E0830"}, {R"(f"{1)", "E0830"},
             {R"(sql"{}")", "E0831"}, {R"(cmd"git {x+.}")", "E0831"},
             {R"(log"{1:.19f}")", "E0832"},
         }) {
        const keel::SourceFile bad("broken_template.keel", "fn f() { let x = " + literal + " }");
        keel::AstContext context;
        keel::DiagEngine errors;
        auto lexed = keel::Lexer(bad, errors).tokenize();
        (void)keel::Parser(bad, lexed, context, errors).parse_file();
        check(std::ranges::any_of(errors.diagnostics(), [&](const auto& diagnostic) {
            return diagnostic.code == code;
        }), code.c_str());
    }
}

int main() {
    test_lexer_asi_and_comments();
    test_template_scanner();
    test_v01_grammar_and_fmt();
    test_wave1_syntax();
    test_formatter_token_spacing_and_comments();
    test_formatter_corpus_and_asi();
    test_formatter_milestone_syntax();
    test_pratt_precedence();
    test_fixture_pass("pass/managers_traits.keel", 8);
    test_fixture_fail_and_json();

    if (g_failed == 0) {
        std::cout << "All keelc Stage-0 frontend tests passed!\n";
        return 0;
    }
    std::cerr << g_failed << " test(s) failed.\n";
    return 1;
}
