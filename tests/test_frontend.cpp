#include "keel/build/registry.hpp"
#include "keel/frontend/ast.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/json.hpp"
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/common/source.hpp"
#include "keel/driver/query_session.hpp"
#include "../src/driver/fmt_tool.hpp"

#include <algorithm>
#include <bit>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <random>
#include <sstream>
#include <string>
#include <variant>
#include <vector>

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

void test_modal_reference_syntax() {
    const keel::SourceFile source("modal.keel", R"(
struct frozen { context: i64 }
fn context(frozen: ref frozen, write: ref mut frozen, read: ref frozen frozen) -> i64 {
    return frozen.context + write.context + read.context
}
fn activation(island: MutIsland[frozen]) -> i64 {
    return island.with_mut(|root:ref mut frozen|-> i64 { root.context })
}
fn member(error: AnyError) -> AnyError { error.context("detail") }
)");
    keel::DiagEngine diagnostics;
    keel::AstContext ast;
    auto tokens = keel::Lexer(source, diagnostics).tokenize();
    auto file = keel::Parser(source, tokens, ast, diagnostics).parse_file();
    check(!diagnostics.has_errors() && file.decls.size() == 4, "modal syntax parses");
    if (file.decls.size() != 4) return;
    const auto& fn = std::get<keel::FnDecl>(ast.decls.get(file.decls[1].index).kind);
    const auto cap = [&](size_t index) {
        return std::get<keel::RefType>(ast.types.get(fn.params[index].type.index).kind).cap;
    };
    check(cap(0) == keel::RefCap::Any && cap(1) == keel::RefCap::Mut && cap(2) == keel::RefCap::Frozen,
          "reference capabilities preserve the contextual use of frozen");
    const auto formatted = format_source(source);
    check(formatted.find("read: ref frozen frozen") != std::string::npos &&
          formatted.find("error.context(\"detail\")") != std::string::npos,
          "modal reference and context member formatting");
    check(format_source(keel::SourceFile("modal.keel", formatted)) == formatted,
          "modal reference formatting is idempotent");
}

void test_lexer_asi_and_comments() {
    // Retain `orelse`: this fixture verifies ASI continuation across it.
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

void test_formatter_colon_colon_spacing() {
    // Retain `::`: this formatter case verifies legacy token compatibility.
    const std::string code =
        "fn decode[T](raw:String)->i64{\n"
        "return T::from_json(raw)\n"
        "}\n"
        "fn make()->i64{\n"
        "return Vec[i64]::new()\n"
        "}\n";
    keel::SourceFile src("qualified.keel", code);
    const std::string formatted = format_source(src);
    check(formatted.find("return T::from_json(raw)") != std::string::npos,
          "formatter keeps `::` compact");
    check(formatted.find("return Vec[i64]::new()") != std::string::npos,
          "formatter keeps generic `::` compact");
    check(format_source({src.path(), formatted}) == formatted,
          "qualified static calls format idempotently");

    keel::DiagEngine diag;
    keel::Lexer lex(src, diag);
    const auto tokens = lex.tokenize();
    check(!diag.has_errors(), "`::` lexes without errors");
    check(std::ranges::count_if(tokens, [](const keel::Token& token) {
              return token.kind == keel::TokenKind::ColonColon;
          }) == 2,
          "`::` is a dedicated token");

    keel::AstContext ctx;
    const auto file = keel::Parser(src, tokens, ctx, diag).parse_file();
    check(!diag.has_errors(), "`::` parses as an associated-call suffix");
    check(file.decls.size() == 2, "qualified static calls stay inside their functions");
}

void test_template_hole_qualified_static_calls() {
    // Retain `::`: this formatter case verifies template-hole compatibility.
    const std::string code =
        "struct User { id: i64 }\n"
        "impl User {\n"
        "    fn make() -> i64 { return 7 }\n"
        "}\n"
        "trait FromJson { fn from_json(raw: String) -> Self }\n"
        "impl FromJson for i64 {\n"
        "    fn from_json(raw: String) -> Self { return 15 }\n"
        "}\n"
        "fn render[T: FromJson](raw: String) -> String {\n"
        "    return f\"{User::make():x}|{T::from_json(raw):X}\"\n"
        "}\n"
        "fn main() {\n"
        "    println(render[i64](\"255\"))\n"
        "}\n";
    keel::SourceFile src("template_qualified.keel", code);
    keel::DiagEngine diag;
    const auto tokens = keel::Lexer(src, diag).tokenize();
    check(!diag.has_errors(), "`::` inside a template hole lexes without E0832");
    check(std::ranges::count_if(tokens, [](const keel::Token& token) {
              return token.kind == keel::TokenKind::ColonColon;
          }) == 2,
          "template holes preserve both `::` tokens");
    check(std::ranges::count_if(tokens, [](const keel::Token& token) {
              return token.kind == keel::TokenKind::TemplateSpec;
          }) == 2,
          "a trailing format spec after a qualified static call is still recognized");

    keel::AstContext ctx;
    const auto file = keel::Parser(src, tokens, ctx, diag).parse_file();
    check(!diag.has_errors(), "qualified static calls inside template holes parse");
    check(file.decls.size() == 6, "template interpolation stays inside its function");

    const auto formatted = format_source(src);
    check(formatted.find(R"(f"{User::make():x}|{T::from_json(raw):X}")") != std::string::npos,
          "formatter preserves `::` and the trailing format spec in one hole");
    check(format_source({src.path(), formatted}) == formatted,
          "qualified template interpolation formats idempotently");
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
            (void)relative;
            const auto path = entry.path().string();
            const auto once = format_source({path, read_file(path)});
            check(format_source({path, once}) == once, ("idempotent formatting for " + path).c_str());
        }
    }
}

void test_formatter_milestone_syntax() {
    // Retain legacy select/catch binders: this formatter case verifies compatibility.
    const keel::SourceFile source("milestone-format.keel", R"(
struct Fixed[T,const N: usize]{items:[N] T}
fn read(ch:Channel)->i64{
return select{recv(ch)=>| value |{value catch | _ |0},tick(0)=>1,}
}
)");
    const auto formatted = format_source(source);
    check(formatted.find("items: [N]T") != std::string::npos, "fmt normalizes fixed-width array type syntax");
    check(formatted.find("recv(ch) => |value|") != std::string::npos, "fmt preserves a select receive binder");
    check(formatted.find("catch |_| 0") != std::string::npos, "fmt preserves a catch binder");
    check(format_source({source.path(), formatted}) == formatted, "milestone syntax formats idempotently");
}

void test_formatter_multiline_import_sort() {
    const keel::SourceFile source("imports.keel", R"(
package demo

import zebra.{
    beta,
    alpha,
}
import alpha.{
    delta,
    charlie,
}

fn value() -> i64 { return 0 }
)");
    const auto formatted = format_source(source);
    const auto alpha = formatted.find("import alpha.{");
    const auto zebra = formatted.find("import zebra.{");
    check(alpha != std::string::npos && zebra != std::string::npos && alpha < zebra,
          "multi-line imports sort by their complete statement");
    check(formatted.find("import alpha.{\n    delta,\n    charlie,\n}") != std::string::npos,
          "multi-line import bodies stay attached to their declaration");
    check(formatted.find("import zebra.{\n    beta,\n    alpha,\n}") != std::string::npos,
          "multi-line import bodies move with their declaration");
    check(format_source({source.path(), formatted}) == formatted,
          "multi-line import sorting is idempotent");
}

void test_formatter_prefix_spacing() {
    const keel::SourceFile source("prefix.keel", R"(
fn f() -> i64 {
    let a = { -1 }
    let b = 0..-1
    if -a > 0 { return 2 }
    let p: []*mut i64 = []
    return 0
}
)");
    const auto formatted = format_source(source);
    check(formatted.find("{ -1 }") != std::string::npos, "unary literals keep normal brace spacing");
    check(formatted.find("0..-1") != std::string::npos, "range endpoints do not gain stray spaces");
    check(formatted.find("if -a > 0") != std::string::npos, "conditional unary values stay compact");
    check(formatted.find("[]*mut i64") != std::string::npos, "array pointer types stay compact");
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

    // Retain the retired spellings: this fixture asserts their migration diagnostics.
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

void test_v02_syntax_formatting() {
    const keel::SourceFile source("v02-format.keel", R"KEEL(package demo.app

@derive ( Display , Debug , Json )
struct Slot {
    key: i64,
    value: i64,
}

fn slice_span(s: String, a: i64, b: i64) -> String {
    return s[ a .. b ]
}

fn visit(map: HashMap[i64, i64]) -> void {
    for(k ,v)in map {
        let _ = k
        let _ = v
    }
}

fn increment() -> Fn {
    return move| x : i64 |-> i64 { x + 1 }
}

fn empty() -> Fn {
    return ||{ 1 }
}

fn size() -> i64 {
    return sizeof [ Slot ] ( )
}

fn ok() -> Result[i64, Err] {
    return Ok()
}

fn bytes() -> Bytes {
    return Bytes
}

fn pointer(data: *mut u8) -> *mut u8 {
    return data as *mut u8
}
)KEEL");
    const auto formatted = format_source(source);
    check(formatted.find("@derive(Display, Debug, Json)") != std::string::npos,
          "fmt keeps @derive list canonical");
    check(formatted.find("s[a..b]") != std::string::npos, "fmt keeps slice ranges tight");
    check(formatted.find("for (k, v) in map") != std::string::npos, "fmt keeps tuple loop bindings");
    check(formatted.find("move |x: i64| -> i64 { x + 1 }") != std::string::npos,
          "fmt keeps capturing closure pipes tight");
    check(formatted.find("return || { 1 }") != std::string::npos, "fmt keeps zero-arg closures");
    check(formatted.find("sizeof[Slot]()") != std::string::npos, "fmt keeps generic calls tight");
    check(formatted.find("return Ok()") != std::string::npos, "fmt keeps bare Ok() calls tight");
    check(formatted.find("return Bytes") != std::string::npos, "fmt keeps bare Bytes types");
    check(formatted.find("*mut u8") != std::string::npos, "fmt keeps pointer mutability tight");
    check(formatted.find("* mut") == std::string::npos, "fmt never splits pointer mutability");
    check(format_source({source.path(), formatted}) == formatted,
          "v0.2 syntax formats idempotently");
}

void test_struct_field_default_formatting() {
    const keel::SourceFile source("struct_defaults_fmt.keel", R"KEEL(package demo.defaults

struct ConnectOpts{pub host:String,pub port:i64=8080,pub tls:bool=false,pub tag:Option[String]=None}

@repr(c)
struct Flags{pub level:i32=7}

struct Page[T]{pub item:T,pub limit:i64=20}
)KEEL");
    keel::DiagEngine diagnostics;
    auto tokens = keel::Lexer(source, diagnostics).tokenize();
    keel::AstContext ast;
    auto file = keel::Parser(source, tokens, ast, diagnostics).parse_file();
    check(!diagnostics.has_errors(), "struct field defaults parse");
    check(file.decls.size() == 3, "struct field defaults declare three structs");

    bool connect_defaults = false, flags_default = false, page_default = false;
    for (const auto decl_id : file.decls) {
        const auto& decl = ast.decls.get(decl_id.index);
        const auto* structure = std::get_if<keel::StructDecl>(&decl.kind);
        if (!structure) continue;
        if (structure->name == "ConnectOpts") {
            check(structure->fields.size() == 4, "ConnectOpts keeps all four fields");
            if (structure->fields.size() == 4) {
                check(structure->fields[1].name == "port" &&
                          structure->fields[1].default_value.valid(),
                      "port retains its default expression");
                check(structure->fields[2].name == "tls" &&
                          structure->fields[2].default_value.valid(),
                      "tls retains its default expression");
                check(structure->fields[3].name == "tag" &&
                          structure->fields[3].default_value.valid(),
                      "tag retains its default expression");
                connect_defaults = structure->fields[1].default_value.valid() &&
                    structure->fields[2].default_value.valid() &&
                    structure->fields[3].default_value.valid();
            }
        } else if (structure->name == "Flags") {
            flags_default = structure->fields.size() == 1 &&
                structure->fields[0].default_value.valid();
        } else if (structure->name == "Page") {
            page_default = structure->fields.size() == 2 &&
                structure->fields[0].name == "item" &&
                !structure->fields[0].default_value.valid() &&
                structure->fields[1].default_value.valid();
        }
    }
    check(connect_defaults && flags_default && page_default,
          "struct field defaults stay attached to their fields");

    const auto formatted = format_source(source);
    check(formatted.find("pub port: i64 = 8080,") != std::string::npos,
          "fmt spaces a defaulted integer field");
    check(formatted.find("pub tls: bool = false,") != std::string::npos,
          "fmt spaces a defaulted bool field");
    check(formatted.find("pub tag: Option[String] = None,") != std::string::npos,
          "fmt spaces a defaulted option field");
    check(formatted.find("pub limit: i64 = 20") != std::string::npos,
          "fmt spaces a generic struct field default");
    check(format_source({source.path(), formatted}) == formatted,
          "struct field defaults format idempotently");
}

void test_import_sorting_and_grouping() {
    const keel::SourceFile source("imports.keel", R"KEEL(package demo.imports

import model
import std.json
// keep me attached
import std.mem
import std.json
import pricing

fn run() -> i64 {
    return 1
}
)KEEL");
    const auto formatted = format_source(source);
    const auto json_position = formatted.find("import std.json");
    const auto mem_position = formatted.find("import std.mem");
    const auto model_position = formatted.find("import model");
    const auto pricing_position = formatted.find("import pricing");
    check(json_position != std::string::npos && mem_position != std::string::npos,
          "std imports are preserved");
    check(json_position < mem_position, "std imports are sorted alphabetically");
    check(mem_position < model_position && model_position < pricing_position,
          "non-std imports follow std imports and are sorted");
    check(formatted.find("// keep me attached") != std::string::npos,
          "attached import comments survive sorting");
    check(formatted.find("import std.json", json_position + 1) == std::string::npos,
          "duplicate imports are removed");
    const auto group_gap = formatted.find("import std.mem\n\nimport model");
    check(group_gap != std::string::npos, "std and local import groups are separated by a blank line");
    check(format_source({source.path(), formatted}) == formatted, "import sorting is idempotent");
}

void test_long_line_wrapping() {
    const keel::SourceFile source("wrapping.keel", R"KEEL(package demo.wrapping

fn wide(first_parameter: i64, second_parameter: i64, third_parameter: i64, fourth_parameter: i64, fifth_parameter: i64) -> i64 {
    let record = Record { first_field: first_parameter, second_field: second_parameter, third_field: third_parameter, fourth_field: fourth_parameter, fifth_field: fifth_parameter }
    return combine(first_parameter, second_parameter, third_parameter, fourth_parameter, fifth_parameter)
}
)KEEL");
    const auto formatted = format_source(source);
    check(formatted.find("fn wide(\n") != std::string::npos, "long parameter lists wrap");
    check(formatted.find("fifth_parameter: i64,\n) -> i64 {") != std::string::npos,
          "wrapped parameter lists get a trailing comma");
    check(formatted.find("Record {\n") != std::string::npos, "long struct initializers wrap");
    check(formatted.find("fifth_field: fifth_parameter,\n") != std::string::npos,
          "wrapped struct fields get a trailing comma");
    check(formatted.find("combine(\n") != std::string::npos, "long call argument lists wrap");
    check(formatted.find("fifth_parameter,\n") != std::string::npos,
          "wrapped call arguments get a trailing comma");
    check(format_source({source.path(), formatted}) == formatted, "wrapping is idempotent");

    for (const auto& line : [&] {
             std::vector<std::string> lines;
             std::istringstream stream(formatted);
             std::string line;
             while (std::getline(stream, line)) lines.push_back(line);
             return lines;
         }()) {
        check(line.size() <= 100, ("wrapped line stays within 100 columns: " + line).c_str());
    }
}

void test_syntax_error_rejection() {
    const auto rejects = [](const std::string& code) {
        keel::SourceFile source("broken.keel", code);
        keel::DiagEngine diagnostics;
        return !keel::Formatter::format(source, diagnostics).has_value();
    };
    check(rejects("fn broken("), "unclosed `(` is rejected");
    check(rejects("fn broken() { if true {\n"), "unclosed `{` is rejected");
    check(rejects("fn broken() { let x = 1 ) }\n"), "stray `)` is rejected");
    check(rejects("fn broken() { let x = \"unterminated }\n"), "unterminated string is rejected");
    check(rejects("fn broken() { let x = 1 # 2 }\n"), "invalid token is rejected");
}

namespace {

struct TempDirectory {
    explicit TempDirectory(std::string name) {
        std::random_device device;
        path = std::filesystem::temp_directory_path() /
               (std::move(name) + "_" + std::to_string(device()));
        std::error_code error;
        std::filesystem::remove_all(path, error);
        std::filesystem::create_directories(path, error);
    }
    ~TempDirectory() {
        std::error_code error;
        std::filesystem::remove_all(path, error);
    }
    std::string write(const std::string& relative, const std::string& contents) const {
        const auto full = path / relative;
        std::filesystem::create_directories(full.parent_path());
        std::ofstream output(full, std::ios::binary | std::ios::trunc);
        output << contents;
        return full.string();
    }
    std::filesystem::path path;
};

int run_fmt_cli(std::vector<std::string> arguments) {
    std::vector<char*> argv;
    argv.reserve(arguments.size());
    for (auto& argument : arguments) argv.push_back(argument.data());
    return keel::driver::run_fmt_cli(static_cast<int>(argv.size()), argv.data());
}

struct StreamSwap {
    StreamSwap(std::istream& input, std::streambuf* input_buffer)
        : input_(input), input_original_(input.rdbuf(input_buffer)) {}
    ~StreamSwap() { input_.rdbuf(input_original_); }
    std::istream& input_;
    std::streambuf* input_original_;
};

struct OutputSwap {
    OutputSwap(std::ostream& output, std::streambuf* output_buffer)
        : output_(output), output_original_(output.rdbuf(output_buffer)) {}
    ~OutputSwap() { output_.rdbuf(output_original_); }
    std::ostream& output_;
    std::streambuf* output_original_;
};

}  // namespace

void test_fmt_cli_recursive_and_check() {
    TempDirectory directory("keelc_fmt_tree");
    const auto main = directory.write("src/main.keel", "fn main()->i64{return 1}");
    const auto nested = directory.write("tests/case.keel", "fn case()->i64{return 2}");
    const auto skipped_build = directory.write("build/generated.keel", "fn build()->i64{return 3}");
    const auto skipped_git = directory.write(".git/hooks.keel", "fn git()->i64{return 4}");
    const auto skipped_modules = directory.write("node_modules/pkg/x.keel", "fn module()->i64{return 5}");

    std::ostringstream output;
    std::ostringstream errors;
    const int status = keel::driver::format_paths({directory.path.string()}, {}, output, errors);
    check(status == 0, "recursive directory formatting succeeds");
    check(read_file(main) == "fn main() -> i64 { return 1 }\n", "recursive formatting rewrites files");
    check(read_file(nested) == "fn case() -> i64 { return 2 }\n", "nested directories are formatted");
    check(read_file(skipped_build) == "fn build()->i64{return 3}", "build directories are skipped");
    check(read_file(skipped_git) == "fn git()->i64{return 4}", ".git directories are skipped");
    check(read_file(skipped_modules) == "fn module()->i64{return 5}",
          "node_modules directories are skipped");

    const auto pending = directory.write("src/pending.keel", "fn pending()->i64{return 6}");
    output.str({});
    output.clear();
    const int check_status =
        keel::driver::format_paths({directory.path.string()}, {.check = true}, output, errors);
    check(check_status == 1, "fmt --check reports pending changes");
    check(output.str().find(pending) != std::string::npos, "fmt --check prints unformatted paths");
    check(read_file(pending) == "fn pending()->i64{return 6}", "fmt --check does not write files");

    std::ostringstream missing_errors;
    check(keel::driver::format_paths({(directory.path / "missing.keel").string()}, {}, output,
                                     missing_errors) == 2,
          "fmt reports missing paths as I/O errors");

    const auto cli_file = directory.write("src/cli.keel", "fn cli()->i64{return 7}");
    std::ostringstream cli_output;
    int cli_status = 0;
    {
        OutputSwap output_swap(std::cout, cli_output.rdbuf());
        cli_status = run_fmt_cli({"keelc", "fmt", cli_file});
    }
    check(cli_status == 0, "run_fmt_cli formats a single file");
    check(read_file(cli_file) == "fn cli() -> i64 { return 7 }\n", "run_fmt_cli writes canonical source");
}

void test_fmt_cli_diff() {
    TempDirectory directory("keelc_fmt_diff");
    const auto path = directory.write("diff.keel", "fn sample()->i64{1}\n");
    std::ostringstream output;
    std::ostringstream errors;
    const int status =
        keel::driver::format_paths({path}, {.check = true, .diff = true}, output, errors);
    const auto diff = output.str();
    check(status == 1, "fmt --check --diff reports pending changes");
    check(diff.find("--- " + path) != std::string::npos, "diff has an old-file header");
    check(diff.find("+++ " + path) != std::string::npos, "diff has a new-file header");
    check(diff.find("@@") != std::string::npos, "diff has a hunk header");
    check(diff.find("-fn sample()->i64{1}") != std::string::npos, "diff shows the old line");
    check(diff.find("+fn sample() -> i64 { 1 }") != std::string::npos, "diff shows the new line");
    check(read_file(path) == "fn sample()->i64{1}\n", "fmt --check --diff does not write files");

    output.str({});
    output.clear();
    const int write_status = keel::driver::format_paths({path}, {.diff = true}, output, errors);
    check(write_status == 0, "fmt --diff still formats the file");
    check(read_file(path) == "fn sample() -> i64 { 1 }\n", "fmt --diff writes canonical source");
    check(output.str().find("@@") != std::string::npos, "fmt --diff prints the change");

    const auto cli_path = directory.write("cli_diff.keel", "fn cli()->i64{2}\n");
    std::ostringstream cli_output;
    int cli_status = 0;
    {
        OutputSwap output_swap(std::cout, cli_output.rdbuf());
        cli_status = run_fmt_cli({"keelc", "fmt", "--check", "--diff", cli_path});
    }
    check(cli_status == 1, "run_fmt_cli --check --diff reports changes");
    check(cli_output.str().find("@@") != std::string::npos, "run_fmt_cli --diff prints a hunk");
    check(read_file(cli_path) == "fn cli()->i64{2}\n", "run_fmt_cli --check does not write");
}

void test_fmt_cli_stdin() {
    std::istringstream input("fn sample()->i64{1}");
    std::ostringstream output;
    {
        StreamSwap input_swap(std::cin, input.rdbuf());
        OutputSwap output_swap(std::cout, output.rdbuf());
        const int status = run_fmt_cli({"keelc", "fmt", "--stdin"});
        check(status == 0, "fmt --stdin succeeds");
    }
    check(output.str() == "fn sample() -> i64 { 1 }\n", "fmt --stdin emits canonical source");

    std::istringstream broken_input("fn broken(");
    std::ostringstream broken_output;
    std::ostringstream broken_errors;
    int broken_status = 0;
    {
        StreamSwap input_swap(std::cin, broken_input.rdbuf());
        OutputSwap output_swap(std::cout, broken_output.rdbuf());
        OutputSwap error_swap(std::cerr, broken_errors.rdbuf());
        broken_status = run_fmt_cli({"keelc", "fmt", "--stdin"});
    }
    check(broken_status == 2, "fmt --stdin rejects syntax errors");

    std::istringstream clean_input("fn sample() -> i64 { 1 }\n");
    {
        StreamSwap input_swap(std::cin, clean_input.rdbuf());
        const int status = run_fmt_cli({"keelc", "fmt", "--check", "--stdin"});
        check(status == 0, "fmt --check --stdin accepts formatted input");
    }
    std::istringstream dirty_input("fn sample()->i64{1}");
    {
        StreamSwap input_swap(std::cin, dirty_input.rdbuf());
        const int status = run_fmt_cli({"keelc", "fmt", "--check", "--stdin"});
        check(status == 1, "fmt --check --stdin reports unformatted input");
    }
}

void test_cleanup_syntax() {
    const keel::SourceFile source("cleanup.keel", R"(
fn cleanup() {
    using let mut resource: Handle=acquire()
    errdefer { release_error(resource) }
    errdefer release_other(resource)
}
)");
    const auto formatted = format_source(source);
    check(formatted.find("using let mut resource: Handle = acquire()") != std::string::npos,
          "using binding formats with its type and initializer");
    check(formatted.find("errdefer { release_error(resource) }") != std::string::npos &&
          formatted.find("errdefer release_other(resource)") != std::string::npos,
          "both errdefer forms format correctly");
    check(format_source({source.path(), formatted}) == formatted, "cleanup formatting is idempotent");
}

void test_lazy_imports(const std::filesystem::path& compiler_directory) {
    const auto fixtures = std::filesystem::path(KEELC_FIXTURE_DIR) / "stage1_conformance";
    const auto positive = (fixtures / "rfc2_pos_lazy.keel").string();
    const auto negative = (fixtures / "rfc2_neg_lazy.keel").string();
    const keel::SourceFile source(positive, read_file(positive));
    keel::AstContext ast;
    keel::DiagEngine diagnostics;
    keel::Lexer lexer(source, diagnostics);
    const auto tokens = lexer.tokenize();
    keel::Parser parser(source, tokens, ast, diagnostics);
    const auto parsed = parser.parse_file();
    check(!diagnostics.has_errors() && parsed.imports.size() == 2 &&
              parsed.imports[0].is_lazy && parsed.imports[1].is_lazy &&
              parsed.imports[1].items == std::vector<std::string>{"route_value"},
          "parse package and selected lazy imports");
    const auto formatted = format_source({positive, "lazy\t import rfc2_routes.{ route_value as mount }\n"});
    check(formatted == "lazy import rfc2_routes.{route_value as mount}\n", "format lazy import");

    keel::driver::SemanticQuerySession compiler;
    const auto [positive_snapshot, allowed] = compiler.analyze(positive);
    check(positive_snapshot && allowed && allowed->semantics && !allowed->diagnostics.has_errors() &&
              allowed->semantics->lazy_calls.size() == 2,
          "suspendable functions can call lazy imports and retain the suspension effect");
    const auto [negative_snapshot, forbidden] = compiler.analyze(negative);
    check(negative_snapshot && forbidden && std::ranges::count_if(forbidden->diagnostics.diagnostics(),
              [](const auto& diagnostic) {
                  return diagnostic.code == "E0920" &&
                      diagnostic.message == "cannot call lazy-imported module inside @no_suspend function";
              }) == 2, "Stage-0 rejects qualified and selected lazy calls in @no_suspend");

    const auto wrapped = (fixtures / "rfc2_neg_lazy_value.keel").string();
    const auto [wrapped_snapshot, indirect] = compiler.analyze(wrapped);
    check(wrapped_snapshot && indirect &&
              std::ranges::any_of(indirect->diagnostics.diagnostics(),
                  [](const auto& diagnostic) { return diagnostic.code == "E0220"; }),
          "a Stage-0 lazy function value retains its suspendable type");

    const auto* metadata = allowed ? allowed->bmeta() : nullptr;
    check(metadata && metadata->lazy_imports == std::vector<std::string>{"rfc2_test.rfc2_routes"},
          "metadata contains sorted unique lazy package names");
    if (!metadata) return;
    keel::sema::BmetaSummary decoded;
    std::string error;
    const bool decoded_ok = keel::sema::BmetaReader::parse(metadata->canonical_json, decoded, error);
    check(decoded_ok && decoded.lazy_imports == metadata->lazy_imports && decoded.pub_fns.size() == 1 &&
              decoded.pub_fns[0].can_inline_accessor(16, true) &&
              !decoded.pub_fns[0].can_inline_accessor(17, true) &&
              !decoded.pub_fns[0].can_inline_accessor(1, false),
          "metadata preserves the inline marker with a 16-op public-layout budget");

    TempDirectory directory("keelc_lazy_import");
#if defined(_WIN32)
    constexpr std::string_view suffix = ".exe";
#else
    constexpr std::string_view suffix = "";
#endif
    const auto output = (directory.path / "compiler.txt").string();
    const auto run_compiler = [&](const char* name, const std::string& arguments) {
        const auto executable = (compiler_directory / (std::string(name) + std::string(suffix))).string();
        auto command = "\"" + executable + "\" " + arguments + " > \"" + output + "\" 2>&1";
#if defined(_WIN32)
        command = "\"" + command + "\"";
#endif
        return std::system(command.c_str());
    };
    const auto run_stage1 = [&](const std::string& arguments) {
        return run_compiler("keelc-stage1", arguments);
    };
    check(run_stage1("check \"" + positive + "\" --emit-bmeta") == 0 &&
              read_file(output) == metadata->canonical_json,
          "Stage-0 and Stage-1 produce byte-identical lazy and inline metadata");
    const auto rejected = run_stage1("check \"" + negative + "\"");
    const auto messages = read_file(output);
    const auto first = messages.find("E0920");
    check(rejected != 0 && first != std::string::npos && messages.find("E0920", first + 5) != std::string::npos,
          "Stage-1 rejects both forms of lazy calls in @no_suspend");
    check(run_stage1("check \"" + wrapped + "\"") != 0 && read_file(output).find("E0220") != std::string::npos,
          "a Stage-1 lazy function value retains its suspendable type");
    const auto plan_args = "check \"" + positive + "\" --target=wasm32-unknown-unknown --wasm-chunks=layered --release";
    const auto stage0_status = run_compiler("keelc-bootstrap", plan_args);
    const auto map = read_file(output);
    check(stage0_status == 0 && map.find("chunk_rfc2_test_rfc2_routes.") != std::string::npos &&
              map.find("\"preload\":{") != std::string::npos,
          "Stage-0 CLI emits the layered import map");
    // The two frontends use different WASM ABIs. Compare their package graphs
    // without the ABI-dependent hashes in the logical IDs.
    const auto import_graph = [](std::string_view contents) {
        const auto plan = keel::sema::JsonReader(contents).read();
        const auto package = [](const std::string& id) { return id.substr(0, id.rfind('@')); };
        std::map<std::string, std::vector<std::string>> preloads;
        for (const auto& [id, _] : std::get<keel::sema::Json::Object>(plan.at("imports").value)) {
            auto& dependencies = preloads[package(id)];
            for (const auto& dep : plan.at("preload").at(id).items())
                dependencies.push_back(package(dep.text()));
        }
        return std::pair{package(plan.at("entry").text()), std::move(preloads)};
    };
    check(stage0_status == 0 && run_stage1(plan_args) == 0 && import_graph(read_file(output)) == import_graph(map),
          "Stage-1 CLI emits the same layered package graph");

    const auto positive_type = (fixtures / "rfc2_pos_lazy_type.keel").string();
    const auto negative_type = (fixtures / "rfc2_neg_lazy_type.keel").string();
    for (const auto* stage : {"keelc-bootstrap", "keelc-stage1"}) {
        check(run_compiler(stage, "check \"" + positive_type + "\"") == 0,
              "both stages accept associated and instance calls on a lazy imported type");
        const auto status = run_compiler(stage, "check \"" + negative_type + "\"");
        const auto errors = read_file(output);
        const auto first_type_error = errors.find("E0920");
        check(status != 0 && first_type_error != std::string::npos &&
                  errors.find("E0920", first_type_error + 5) != std::string::npos,
              "both stages reject both lazy imported type calls in @no_suspend");
    }

    const auto identities = (fixtures / "rfc2_context_identity.keel").string();
    const auto identity_args = "check \"" + identities + "\"";
    const auto fingerprint = keel::build::package_fingerprint("rfc2_context_identity");
    const auto type_id = keel::build::semantic_id_64(fingerprint, "Item");
    const auto key_id = keel::build::semantic_id_64(fingerprint, "rfc2_context_identity.REQUEST");
    const auto emit_llvm = identity_args + " --emit-llvm";
    check(run_compiler("keelc-bootstrap", emit_llvm) == 0, "Stage-0 emits semantic IDs");
    const auto stage0_ir = read_file(output);
    check(run_stage1(emit_llvm) == 0, "Stage-1 emits semantic IDs");
    const auto stage1_ir = read_file(output);
    for (const auto id : {type_id, key_id}) {
        const auto constant = "i64 " + std::to_string(std::bit_cast<int64_t>(id));
        check(stage0_ir.contains(constant) && stage1_ir.contains(constant),
              "both stages use the defining package fingerprint for semantic IDs");
    }
    const auto identity_kir = (directory.path / "identity.kir").string();
    check(run_stage1(identity_args + " --emit-kir=\"" + identity_kir + "\"") == 0 &&
              read_file(identity_kir).contains("CTX_SLOT $ctx." + std::to_string(key_id) + " \"" + fingerprint + "\"") &&
              read_file(identity_kir).contains("ATTR struct Item package_fingerprint \"" + fingerprint + "\"") &&
              read_file(identity_kir).contains("ATTR struct Widget package_fingerprint \"" +
                  keel::build::package_fingerprint("rfc2_test.rfc2_routes") + "\""),
          "Stage-1 KIR records the origin of the context slot and type IDs");
    check(run_compiler("keelc-bootstrap", identity_args + " --emit-bmeta") == 0,
          "Stage-0 emits public context metadata");
    const auto stage0_bmeta = read_file(output);
    check(run_stage1(identity_args + " --emit-bmeta") == 0 && read_file(output) == stage0_bmeta &&
              stage0_bmeta.contains(std::to_string(key_id)),
          "both stages serialize the same full-width context slot ID");

    const auto width = (fixtures / "rfc2_width.keel").string();
    const auto width_args = "check \"" + width + "\" --wasm-chunks=single --emit-bmeta --target=";
    check(run_stage1(width_args + "wasm32-unknown-unknown") == 0 &&
              read_file(output).find("only_32") != std::string::npos &&
              read_file(output).find("4294967295") != std::string::npos,
          "Stage-1 wasm32 selects 32-bit cfg and usize constant evaluation");
    check(run_stage1(width_args + "wasm64-unknown-unknown") == 0 &&
              read_file(output).find("only_64") != std::string::npos &&
              read_file(output).find("18446744073709551615") != std::string::npos,
          "Stage-1 wasm64 selects 64-bit cfg and usize constant evaluation");
}

int main(int argc, char** argv) {
    if (argc > 0) test_lazy_imports(std::filesystem::absolute(argv[0]).parent_path());
    test_cleanup_syntax();
    test_modal_reference_syntax();
    test_lexer_asi_and_comments();
    test_template_scanner();
    test_v01_grammar_and_fmt();
    test_wave1_syntax();
    test_formatter_token_spacing_and_comments();
    test_formatter_colon_colon_spacing();
    test_template_hole_qualified_static_calls();
    test_formatter_corpus_and_asi();
    test_formatter_milestone_syntax();
    test_formatter_multiline_import_sort();
    test_formatter_prefix_spacing();
    test_v02_syntax_formatting();
    test_struct_field_default_formatting();
    test_import_sorting_and_grouping();
    test_long_line_wrapping();
    test_syntax_error_rejection();
    test_fmt_cli_recursive_and_check();
    test_fmt_cli_diff();
    test_fmt_cli_stdin();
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
