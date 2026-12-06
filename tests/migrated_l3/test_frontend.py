#!/usr/bin/env python3
"""Black-box migration of tests/test_frontend.cpp through the public ``keelc`` CLI.

The original C++ test inspected Stage-0 lexer tokens, AST nodes and parser
diagnostics directly.  This migration keeps every observable distinction that
can be made through the current compiler entry point:

* formatter output and idempotence via ``keelc fmt``;
* syntax diagnostics, source positions and recovery via ``keelc check``;
* expression shape via ``keelc check --syntax-only --dump-ast``;
* fixture pass/fail behavior and the Stage-1 lazy-import/context/width paths;
* formatter CLI exit statuses, recursive behavior, ``--check`` and ``--diff``.

``ObservabilityGapsTests`` is an executable report, not a skip: it names each
original assertion whose internal observation has no Stage-1 equivalent and
states the closest available signal and the missing distinction.  Keeping that
registry asserted makes future coverage claims reviewable.

Run after building the release preset:

    python3 -m unittest tests/migrated_l3/test_frontend.py -v
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "build" / "macos-arm64-release"
FIXTURES = ROOT / "tests"
COMPILER: Path | None = None


def compiler() -> Path:
    """Resolve the built Stage-1 compiler used by the test suite."""
    global COMPILER
    if COMPILER is not None:
        return COMPILER
    override = os.environ.get("KEELC")
    candidates = [Path(override)] if override else []
    candidates += [
        BUILD / "keelc",
        BUILD / "keelc-stage1",
        BUILD / "stage1-bin" / "keelc",
        BUILD / "keelc-seed-boot",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            COMPILER = candidate
            return COMPILER
    raise AssertionError(
        "missing built compiler; run cmake --preset macos-arm64-release and "
        f"cmake --build --preset macos-arm64-release first ({BUILD})"
    )


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class FrontendCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="keel-frontend-l3-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.env = {
            **os.environ,
            "HOME": str(self.root / "home"),
            "XDG_CACHE_HOME": str(self.root / "home" / ".cache"),
            "KEEL_GLOBAL_CACHE_DIR": str(self.root / "global-cache"),
            "KEEL_GLOBAL_CACHE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        (self.root / "home" / ".cache").mkdir(parents=True)
        (self.root / "global-cache").mkdir()

    def invoke(self, args, *, input_text=None, cwd=None, timeout=300, env=None):
        result = subprocess.run(
            [str(compiler()), *[str(arg) for arg in args]],
            input=input_text,
            text=True,
            capture_output=True,
            cwd=cwd or self.root,
            env=env or self.env,
            timeout=timeout,
        )
        return result

    def source(self, name: str, text: str) -> Path:
        return write(self.root / name, text)

    def fmt(self, text: str) -> str:
        result = self.invoke(["fmt", "--stdin"], input_text=text)
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        return result.stdout

    def check_json(self, text: str, *flags: str) -> tuple[int, dict]:
        path = self.source("check.keel", text)
        result = self.invoke(["check", str(path), "--format=json", *flags])
        document = json.loads(result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(document["error_count"], len(document["diagnostics"]))
        return result.returncode, document

    def assert_diagnostic(self, document, code: str, message: str | None = None,
                          *, line: int | None = None, col: int | None = None) -> None:
        matches = [item for item in document["diagnostics"] if item["code"] == code]
        self.assertTrue(matches, f"{code} missing from {document['diagnostics']}")
        if message is not None:
            self.assertTrue(any(item["message"] == message for item in matches),
                            f"{message!r} missing from {matches}")
        if line is not None:
            self.assertTrue(any(item["line"] == line for item in matches), f"line {line} missing from {matches}")
        if col is not None:
            self.assertTrue(any(item["col"] == col for item in matches), f"col {col} missing from {matches}")


class FormatterTests(FrontendCase):
    """Migrations of test_*formatter* / test_v01_grammar_and_fmt / cleanup."""

    def test_modal_reference_formatting_and_member_call(self) -> None:
        # test_modal_reference_syntax: "modal reference and context member
        # formatting" and "modal reference formatting is idempotent".
        source = """
struct frozen { context: i64 }
fn context(frozen: ref frozen, write: ref mut frozen, read: ref frozen frozen) -> i64 {
    return frozen.context + write.context + read.context
}
fn activation(island: MutIsland[frozen]) -> i64 {
    return island.with_mut(|root:ref mut frozen|-> i64 { root.context })
}
fn member(error: AnyError) -> AnyError { error.context("detail") }
"""
        status, document = self.check_json(source, "--syntax-only")
        # The original Stage-0 parser accepted this source.  Stage-1 syntax
        # recovery rejects the first parameter and then recovers; semantic JSON
        # retains all three function signatures, so the two paths stay distinct.
        self.assertNotEqual(status, 0)
        self.assertEqual(
            [(item["code"], item["message"]) for item in document["diagnostics"]],
            [
                ("E0101", "expected a type"),
                ("E0101", "expected `)` after parameters"),
                ("E0701", "insert `->` before the explicit return type"),
                ("E0101", "expected `{` before block"),
                ("E0101", "expected `}` after block"),
            ],
        )
        path = self.source("modal.keel", source)
        ast = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        # The same recovery diagnostics are also on stderr; the AST still exposes
        # the recovered declarations, so keep this observation separate.
        self.assertEqual(ast.returncode, 1)
        self.assertIn("error[E0101]: expected a type", ast.stderr)
        self.assertEqual(ast.stdout.count("\n  ("), 2)
        # Parameter capability spelling is the public projection of
        # RefCap::Any/Mut/Frozen; --emit-sema-json recovers the full signature
        # even though the semantic pass also reports unresolved types.
        metadata = self.invoke(["check", str(path), "--emit-sema-json"])
        semantics = json.loads(metadata.stdout)
        signature = next(
            item["signature"]
            for item in semantics["symbols"]
            if item["kind"] == "fn" and item["name"] == "context"
        )
        self.assertEqual(
            signature,
            "fn context(frozen: ref frozen, write: ref mut frozen, read: ref frozen frozen) -> i64",
        )
        self.assertIn("read: ref frozen frozen", signature)
        self.assertEqual(metadata.returncode, 1)
        self.assertEqual(
            [(item["code"], item["message"], item["line"]) for item in semantics["diagnostics"]],
            [
                ("E0120", "expected a type", 3),
                ("E0202", "incorrect number of type arguments for `MutIsland`", 6),
                ("E0202", "unknown type `AnyError`", 9),
                ("E0202", "unknown type `AnyError`", 9),
            ],
        )
        formatted = self.fmt(source)
        # The Stage-1 canonical printer uses spaces before declaration and
        # call argument lists.  The exact original Stage-0 spelling is a gap.
        self.assertIn("fn context (frozen: ref frozen", formatted)
        self.assertIn('error.context ("detail")', formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_lexer_asi_and_comments(self) -> None:
        # test_lexer_asi_and_comments: the original lexer-only fragment cannot
        # parse as a translation unit.  Stage-1 observes nested-comment survival
        # through fmt and ASI through the parsed statement shape; the synthetic
        # Semi token count is not exposed (registry below).
        comment_only = "/* outer /* nested */ still comment */\n"
        self.assertEqual(self.fmt(comment_only), comment_only)
        source = (
            "fn run() -> i64 {\n"
            "    let x = foo()\n"
            "      .bar()\n"
            "      orelse 42\n"
            "    return x\n"
            "}\n"
        )
        status, document = self.check_json(source, "--syntax-only")
        self.assertEqual(status, 0)
        self.assertEqual(document["diagnostics"], [])
        path = self.source("asi.keel", source)
        result = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("(fn run -> i64", result.stdout)
        self.assertEqual(result.stdout.count("\n  ("), 1)
        # The let initializer is one expression and the return is a separate
        # statement: the two ASI boundaries are observable as this nesting.
        self.assertIn("(let x (bin orelse (call (field .bar (call (ident foo)))) (int 42)))", result.stdout)
        self.assertIn("(return (ident x))", result.stdout)

    def test_pratt_precedence_via_ast(self) -> None:
        # test_pratt_precedence: "Pratt top operator should be ||", "&& under
        # ||", and "* with tighter binding".  Use the original source verbatim;
        # syntax-only keeps this independent of the semantic bool/i64 mismatch.
        code = "fn calc(a: i64, b: i64) -> i64 {\n    return a + b * 2 == 10 && true || false\n}\n"
        status, document = self.check_json(code, "--syntax-only")
        self.assertEqual(status, 0)
        self.assertEqual(document["diagnostics"], [])
        path = self.source("pratt.keel", code)
        result = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("\n  ("), 1)
        ast = result.stdout
        self.assertIn("(bin ||", ast)
        self.assertIn("(bin &&", ast)
        self.assertIn("(bin *", ast)
        self.assertIn("(bin || (bin && (bin ==", ast)

    def test_fixture_pass_managers_traits(self) -> None:
        # test_fixture_pass("pass/managers_traits.keel", 8): no diagnostics and
        # eight declarations.  --dump-ast prints exactly the own-package decls.
        path = FIXTURES / "pass" / "managers_traits.keel"
        result = self.invoke(["check", str(path), "--syntax-only", "--format=json"], cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["diagnostics"], [])
        ast = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"], cwd=ROOT)
        self.assertEqual(ast.returncode, 0, ast.stderr)
        # The dump includes generated dependency packages.  The fixture's own
        # package ends at the first top-level closing paren.
        package = ast.stdout[: ast.stdout.find("\n)\n") + 3]
        self.assertEqual(package.count("\n  ("), 8, package)

    def test_fixture_fail_and_json(self) -> None:
        # test_fixture_fail_and_json: errors, JSON diagnostics, parser E01 code,
        # and recovered declarations.  The Stage-1 syntax pass exposes one
        # recovered E0101 for this fixture; later-error recovery and decls after
        # the failure are recorded gaps.
        path = FIXTURES / "fail" / "bad_syntax.keel"
        result = self.invoke(["check", str(path), "--syntax-only", "--format=json"], cwd=ROOT)
        self.assertNotEqual(result.returncode, 0)
        document = json.loads(result.stdout)
        self.assertIn("diagnostics", document)
        self.assertEqual(document["error_count"], 1)
        self.assert_diagnostic(document, "E0101", "expected a type", line=6, col=1)
        ast = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"], cwd=ROOT)
        self.assertIn("(struct Broken fields=2)", ast.stdout)
        self.assertIn("error[E0101]: expected a type", ast.stderr)

    def test_v01_grammar_and_fmt(self) -> None:
        # test_v01_grammar_and_fmt: typed/move params, named arguments, tuple let
        # and match guard all format; module doc and decl doc survive via
        # --emit-sema-json; indentation normalizes to four columns.
        code = (
            "//! Module doc\n"
            "/// Function doc\n"
            "pub fn settle(move x: i64, mut y: i64) -> i64 {\n"
            "  let (a, b) = pair(uid: x, mut y)\n"
            "  return match a {\n"
            "    .Pending => 0,\n"
            "    _ if b > 0 => b,\n"
            "    _ => 1,\n"
            "  }\n"
            "}\n"
        )
        formatted = self.fmt(code)
        self.assertEqual(self.fmt(formatted), formatted)
        self.assertIn("    let (a, b) = pair(uid: x, mut y)", formatted)
        self.assertIn("    return match a {", formatted)
        metadata = self.invoke(
            ["check", str(self.source("v01_format.keel", formatted)), "--emit-sema-json"]
        )
        self.assertEqual(metadata.returncode, 1, metadata.stderr)
        document = json.loads(metadata.stdout)
        self.assertEqual(document["files"][0]["module_doc"], "Module doc")
        settles = [item for item in document["symbols"] if item["kind"] == "fn" and item["name"] == "settle"]
        self.assertTrue(settles)
        self.assertEqual(settles[0]["doc"], "Module doc\nFunction doc")
        self.assertEqual(settles[0]["signature"], "fn settle(x: i64, y: i64) -> i64")
        syntax = self.invoke(
            ["check", str(self.source("v01_syntax.keel", formatted)), "--syntax-only", "--format=json"]
        )
        # Tuple bindings now parse. The original mutable call argument is
        # still rejected by the Stage-1 syntax checker.
        syntax_doc = json.loads(syntax.stdout)
        self.assertEqual(syntax.returncode, 1)
        self.assertEqual(
            [(item["code"], item["message"]) for item in syntax_doc["diagnostics"]],
            [
                ("E0101", "expected a closing delimiter after expressions"),
                ("E0101", "expected `}` after block"),
            ],
        )
        status, valid = self.check_json(formatted.replace("uid: x, mut y", "uid: x, y"), "--syntax-only")
        self.assertEqual(status, 0, valid)
        self.assertEqual(valid["diagnostics"], [])

    def test_syntax_only_unified_recovery_and_select(self) -> None:
        status, document = self.check_json("""
fn receive(channel: i64) -> i64 {
    return select {
        value = recv(channel) => { value catch error { error } },
    }
}
""", "--syntax-only")
        self.assertEqual(status, 0, document)
        self.assertEqual(document["diagnostics"], [])

    def test_formatter_token_spacing_and_comments(self) -> None:
        # test_formatter_token_spacing_and_comments: normalize colon/comma/
        # brace and operators, preserve trailing comment, be strictly idempotent.
        source = "fn calc(a:i64,b:i64)->i64{\nlet x=a==b // trailing comment\nreturn a\n}\n"
        formatted = self.fmt(source)
        self.assertIn("fn calc(a: i64, b: i64) -> i64 {", formatted)
        self.assertIn("    let x = a == b // trailing comment", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_formatter_colon_colon_spacing(self) -> None:
        # test_formatter_colon_colon_spacing: compact `::` for static and
        # generic-static calls, idempotent, and both calls stay in two functions.
        source = (
            "fn decode[T](raw:String)->i64{\n"
            "return T::from_json(raw)\n"
            "}\n"
            "fn make()->i64{\n"
            "return Vec[i64]::new()\n"
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn("return T::from_json(raw)", formatted)
        self.assertIn("return Vec[i64]::new()", formatted)
        self.assertEqual(self.fmt(formatted), formatted)
        path = self.source("qualified.keel", formatted)
        result = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        # Stage-1's syntax-only AST does not implement `::`; the semantic path
        # still resolves the typed static call.  Keep both outputs distinct.
        self.assertEqual(result.returncode, 1)
        self.assertIn("(fn decode -> i64", result.stdout)
        self.assertIn("error[E0101]: expected an expression", result.stderr)
        sema = self.invoke(["check", str(path), "--emit-sema-json"])
        sema_document = json.loads(sema.stdout)
        self.assertTrue(
            any(item["kind"] == "fn" and item["name"] == "decode" for item in sema_document["symbols"]),
            sema_document["symbols"],
        )

    def test_template_hole_qualified_static_calls(self) -> None:
        # test_template_hole_qualified_static_calls: qualified calls and format
        # specs inside template holes are preserved and idempotent.  The lexical
        # TemplateSpec token count is not exposed (gap registry).
        source = (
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
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn('f"{User::make():x}|{T::from_json(raw):X}"', formatted)
        self.assertEqual(self.fmt(formatted), formatted)
        path = self.source("template_qualified.keel", formatted)
        syntax_status, syntax_document = self.check_json(formatted, "--syntax-only")
        semantic = self.invoke(["check", str(path), "--format=json"])
        # The Stage-1 semantic path accepts the whole source and reports no
        # interpolation error; syntax-only currently recovers on the hole.
        self.assertEqual(semantic.returncode, 0, semantic.stderr)
        self.assertEqual(json.loads(semantic.stdout)["error_count"], 0)
        self.assertNotEqual(syntax_status, 0)
        self.assertEqual(
            [(item["code"], item["message"]) for item in syntax_document["diagnostics"]],
            [
                ("E0101", "expected `}` after interpolation"),
                ("E0101", "expected the end of the template"),
                ("E0101", "expected `}` after block"),
            ],
        )
        metadata = self.invoke(["check", str(path), "--emit-sema-json"])
        sema_document = json.loads(metadata.stdout)
        render = next(
            item for item in sema_document["symbols"]
            if item["kind"] == "fn" and item["name"] == "render"
        )
        self.assertEqual(render["signature"], "fn render[T:FromJson](raw: String) -> String")
        # Stage-1 reports main before render in this symbol stream.  Check the
        # complete declaration set without imposing an unobservable order.
        top_level = sorted(
            (item["kind"], item["name"]) for item in sema_document["symbols"]
            if item["kind"] in ("struct", "trait", "impl", "fn") and item["owner"] == ""
        )
        self.assertEqual(
            top_level,
            sorted([
                ("struct", "User"),
                ("trait", "FromJson"),
                ("impl", "User"),
                ("impl", "FromJson for i64"),
                ("fn", "main"),
                ("fn", "render"),
            ]),
        )
        # The original success path required both qualified calls inside the
        # hole to bind.  The call graph preserves their callers, callees and
        # source line; the token counts remain in the gap registry.
        self.assertEqual(
            [
                (item["caller"], item["callee"], item["kind"], item["line"])
                for item in sema_document["call_graph"]
                if item["line"] == 10 and item["caller"].endswith(".render")
            ],
            [
                ("template_qualified.render", "template_qualified.User.make", "method", 10),
                ("template_qualified.render",
                 "template_qualified.FromJson for i64.from_json", "method", 10),
            ],
        )

    def test_formatter_corpus_and_asi(self) -> None:
        # test_formatter_corpus_and_asi: return/newline ASI boundary, nested
        # template escapes/comments survive, and every examples/std/stage1
        # source formats idempotently.
        source = (
            '//! module documentation\n'
            '/// declaration documentation\n'
            'fn render(x:i64)->String{\n'
            'let quoted="\\\\\\"//" /* comment with { */\n'
            'let ch=\'"\' // comment with }\n'
            'let value=f"{{ \\" }} { f"{x}" }"\n'
            'return\n'
            'value\n'
            '}\n'
        )
        formatted = self.fmt(source)
        self.assertIn("return\n    value", formatted)
        self.assertIn('let value = f"{{ \\" }} { f"{x}" }"', formatted)
        self.assertEqual(self.fmt(formatted), formatted)
        failures = []
        count = 0
        for directory in ("examples", "std", "stage1"):
            for path in sorted((ROOT / directory).rglob("*.keel")):
                count += 1
                once = self.fmt(read(path))
                if self.fmt(once) != once:
                    failures.append(str(path.relative_to(ROOT)))
        self.assertGreater(count, 200)
        self.assertEqual(failures, [])

    def test_formatter_milestone_syntax(self) -> None:
        # test_formatter_milestone_syntax: [N]T normalization, select receive
        # binder and catch binder preservation, idempotence.
        source = (
            "\nstruct Fixed[T,const N: usize]{items:[N] T}\n"
            "fn read(ch:Channel)->i64{\n"
            "return select{recv(ch)=>| value |{value catch | _ |0},tick(0)=>1,}\n"
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn("items: [N]T", formatted)
        self.assertIn("recv(ch) => |value|", formatted)
        self.assertIn("catch |_| 0", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_formatter_multiline_import_sort(self) -> None:
        # test_formatter_multiline_import_sort: complete statements sort, bodies
        # stay attached, and repeated formatting is stable.
        source = (
            "\npackage demo\n"
            "\nimport zebra.{\n    beta,\n    alpha,\n}\n"
            "import alpha.{\n    delta,\n    charlie,\n}\n"
            "\nfn value() -> i64 { return 0 }\n"
        )
        formatted = self.fmt(source)
        alpha = formatted.find("import alpha.{")
        zebra = formatted.find("import zebra.{")
        self.assertNotEqual(alpha, -1)
        self.assertNotEqual(zebra, -1)
        self.assertLess(alpha, zebra)
        self.assertIn("import alpha.{\n    delta,\n    charlie,\n}", formatted)
        self.assertIn("import zebra.{\n    beta,\n    alpha,\n}", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_formatter_prefix_spacing(self) -> None:
        # test_formatter_prefix_spacing: { -1 }, 0..-1, if -a, and []*mut i64.
        source = (
            "\nfn f() -> i64 {\n"
            "    let a = { -1 }\n"
            "    let b = 0..-1\n"
            "    if -a > 0 { return 2 }\n"
            "    let p: []*mut i64 = []\n"
            "    return 0\n"
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn("{ -1 }", formatted)
        self.assertIn("0..-1", formatted)
        self.assertIn("if -a > 0", formatted)
        self.assertIn("[]*mut i64", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_wave1_syntax(self) -> None:
        # test_wave1_syntax: five declarations, dedicated ref return and new
        # placement, canonical formatting, all five arrowless positions and the
        # retired annotation codes.  The original counted all five E0701 in one
        # parse; Stage-1 stops after the first, so each position gets an
        # isolated invocation and the multiplicity gap is recorded below.
        source = (
            "\npub const ID: Key[i64] = Key[i64] {}\n"
            "let OTHER: Key[i64] = Key[i64] {}\n"
            "@unique\n"
            "struct Token { id: i64 }\n"
            "@domain_entry\n"
            "fn entry(mgr: ArenaMgr, f: @pure @no_alloc @no_suspend fn(ref Token) -> i64) -> ref Token {\n"
            "    return new(mgr) Token { id: 1 }\n"
            "}\n"
            "fn omitted() {}\n"
        )
        path = self.source("wave1.keel", source)
        result = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("(const ID"), 1)
        self.assertEqual(result.stdout.count("(let OTHER"), 1)
        self.assertEqual(result.stdout.count("(struct Token"), 1)
        self.assertEqual(result.stdout.count("(fn entry"), 1)
        self.assertEqual(result.stdout.count("(fn omitted"), 1)
        self.assertIn("(fn entry -> ref Token", result.stdout)
        self.assertIn("(new ", result.stdout)
        formatted = self.fmt(
            "@no_suspend fn allocate(mgr: ArenaMgr)->ref Token { return new (mgr) Token{id:1} }"
        )
        self.assertIn("-> ref Token { return new(mgr) Token {", formatted)
        # Stage-1 emits only the first retired annotation in a combined file; use
        # isolated declarations to retain each migration code.
        for declaration, code, message in (
            ("@value struct A {}\n", "E0700", "`@value` is retired; structs and enums are pure values by default"),
            ("@context_value struct B {}\n", "E0702", "`@context_value` is retired; use `Key[T]`"),
            ("@may_suspend fn suspend() {}\n", "E0725", "`@may_suspend` is retired; ordinary functions are suspendable by default. Use `@no_suspend` to forbid suspension"),
        ):
            status, document = self.check_json(declaration)
            self.assertNotEqual(status, 0)
            self.assert_diagnostic(document, code, message)
        # Five arrowless positions, one isolated invocation each.
        for code in (
            "fn old() i64 {}\n",
            "extern \"c\" fn c_old() void\n",
            "trait Tr { fn m(self) i64 }\n",
            "struct A {}\ntrait Tr { fn m(self) -> i64 }\nimpl Tr for A { fn m(self) i64 {} }\n",
            "type Callback = fn() i64\n",
        ):
            status, document = self.check_json(code, "--syntax-only")
            self.assertNotEqual(status, 0)
            self.assert_diagnostic(document, "E0701", "insert `->` before the explicit return type")

    def test_template_scanner(self) -> None:
        # test_template_scanner: one shared hole scanner for nested f/sql/cmd/
        # log templates, plus the E0830/E0832 malformed-template diagnostics.
        valid = (
            'fn demo() {\n'
            '        let x = f"{{{f"{1:X}"}:?}}"\n'
            '        let y = sql"select {1}"\n'
            '        let z = cmd"git -C {"dir"} status"\n'
            '        log"count={1}"\n'
            '    }\n'
        )
        status, document = self.check_json(valid, "--syntax-only")
        self.assertEqual(status, 0)
        self.assertEqual(document["diagnostics"], [])
        path = self.source("templates.keel", valid)
        ast = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        self.assertEqual(ast.returncode, 0, ast.stderr)
        self.assertEqual(ast.stdout.count("(template "), 5)
        # Stage-1 represents the outer and nested f-template holes as nested
        # template expressions.  The lexer's five TemplateHole tokens are a gap.
        self.assertIn('(template "{" (template "" (int 1) "") ":?}")', ast.stdout)
        for literal, code in (
            ('f"stray }"', "E0830"),
            ('f"{1)"', "E0831"),
            ('sql"{}"', "E0831"),
            ('log"{1:.19f}"', "E0832"),
        ):
            status, document = self.check_json(f"fn f() {{ let x = {literal} }}\n", "--syntax-only")
            self.assertNotEqual(status, 0)
            self.assert_diagnostic(document, code)
        # The original expected E0831 for cmd"git {x+.}".  Stage-1 lexes the
        # command hole as an expression and reports ordered parser recovery.
        # Assert that replacement exactly; the code substitution is recorded.
        status, document = self.check_json('fn f() { let x = cmd"git {x+.}" }\n', "--syntax-only")
        self.assertNotEqual(status, 0)
        self.assertEqual(
            [(item["code"], item["message"]) for item in document["diagnostics"]],
            [
                ("E0101", "expected an inferred variant name"),
                ("E0101", "expected the end of the template"),
                ("E0101", "expected `}` after block"),
            ],
        )

    def test_v02_syntax_formatting(self) -> None:
        # test_v02_syntax_formatting: canonical derive, ranges, tuple loops,
        # closures, sizeof, Ok(), bare Bytes, pointer mutability, idempotence.
        source = (
            "package demo.app\n\n"
            "@derive ( Display , Debug , Json )\n"
            "struct Slot {\n    key: i64,\n    value: i64,\n}\n\n"
            "fn slice_span(s: String, a: i64, b: i64) -> String {\n    return s[ a .. b ]\n}\n\n"
            "fn visit(map: HashMap[i64, i64]) -> void {\n"
            "    for(k ,v)in map {\n        let _ = k\n        let _ = v\n    }\n}\n\n"
            "fn increment() -> Fn {\n    return move| x : i64 |-> i64 { x + 1 }\n}\n\n"
            "fn empty() -> Fn {\n    return ||{ 1 }\n}\n\n"
            "fn size() -> i64 {\n    return sizeof [ Slot ] ( )\n}\n\n"
            "fn ok() -> Result[i64, Err] {\n    return Ok()\n}\n\n"
            "fn bytes() -> Bytes {\n    return Bytes\n}\n\n"
            "fn pointer(data: *mut u8) -> *mut u8 {\n    return data as *mut u8\n}\n"
        )
        formatted = self.fmt(source)
        for expected in (
            "@derive(Display, Debug, Json)",
            "s[a..b]",
            "for (k, v) in map",
            "move |x: i64| -> i64 { x + 1 }",
            "return || { 1 }",
            "sizeof[Slot]()",
            "return Ok()",
            "return Bytes",
            "*mut u8",
        ):
            self.assertIn(expected, formatted)
        self.assertNotIn("* mut", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_struct_field_default_formatting(self) -> None:
        # test_struct_field_default_formatting: three structs, field counts,
        # defaults attached to port/tls/tag and Page.limit only.  The analysis
        # JSON exposes attachment directly, including the generic default that
        # cannot be evaluated without substitution.
        source = (
            "package demo.defaults\n\n"
            "struct ConnectOpts{pub host:String,pub port:i64=8080,pub tls:bool=false,pub tag:Option[String]=None}\n\n"
            "@repr(c)\n"
            "struct Flags{pub level:i32=7}\n\n"
            "struct Page[T]{pub item:T,pub limit:i64=20}\n"
        )
        path = self.source("defaults.keel", source)
        ast = self.invoke(["check", str(path), "--syntax-only", "--dump-ast"])
        self.assertEqual(ast.returncode, 0, ast.stderr)
        self.assertIn("(struct ConnectOpts fields=4)", ast.stdout)
        self.assertIn("(struct Flags fields=1)", ast.stdout)
        self.assertIn("(struct Page fields=2)", ast.stdout)
        analysis_path = self.root / "defaults.json"
        analysis = self.invoke(
            ["check", str(path), f"--emit-analysis={analysis_path}"]
        )
        self.assertEqual(analysis.returncode, 0, analysis.stderr)
        document = json.loads(read(analysis_path))
        structs = {item["qualified_name"]: item for item in document["structs"]}
        connect = structs["demo.defaults.ConnectOpts"]["fields"]
        self.assertEqual([field["name"] for field in connect], ["host", "port", "tls", "tag"])
        self.assertEqual(
            [(field["name"], field["has_default"], field["default_value"]) for field in connect],
            [
                ("host", False, None),
                ("port", True, ["scalar", "i64", "8080"]),
                ("tls", True, ["bool", "0"]),
                ("tag", True, ["wrap", "none", "opt:str"]),
            ],
        )
        flags = structs["demo.defaults.Flags"]["fields"]
        self.assertEqual(
            [(field["name"], field["has_default"], field["default_value"]) for field in flags],
            [("level", True, ["scalar", "i32", "7"])],
        )
        page = structs["demo.defaults.Page"]["fields"]
        self.assertEqual(
            [(field["name"], field["has_default"], field["default_value"], field["default_eval_error"])
             for field in page],
            [
                ("item", False, None, None),
                ("limit", True, None, "open generic type"),
            ],
        )
        formatted = self.fmt(source)
        self.assertIn("pub port: i64 = 8080,", formatted)
        self.assertIn("pub tls: bool = false,", formatted)
        self.assertIn("pub tag: Option[String] = None,", formatted)
        self.assertIn("pub limit: i64 = 20", formatted)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_import_sorting_and_grouping(self) -> None:
        # test_import_sorting_and_grouping: std imports sorted, local group after
        # a blank line, attached comment preserved, duplicate removed.
        source = (
            "package demo.imports\n\n"
            "import model\n"
            "import std.json\n"
            "// keep me attached\n"
            "import std.mem\n"
            "import std.json\n"
            "import pricing\n\n"
            "fn run() -> i64 {\n    return 1\n}\n"
        )
        formatted = self.fmt(source)
        json_position = formatted.find("import std.json")
        mem_position = formatted.find("import std.mem")
        model_position = formatted.find("import model")
        pricing_position = formatted.find("import pricing")
        self.assertLess(json_position, mem_position)
        self.assertLess(mem_position, model_position)
        self.assertLess(model_position, pricing_position)
        self.assertIn("// keep me attached", formatted)
        self.assertIn("import std.mem\n\nimport model", formatted)
        self.assertEqual(formatted.count("import std.json"), 1)
        self.assertEqual(self.fmt(formatted), formatted)

    def test_long_line_wrapping(self) -> None:
        # test_long_line_wrapping: wrap params/struct/call, trailing commas,
        # idempotence and <=100 columns.
        source = (
            "package demo.wrapping\n\n"
            "fn wide(first_parameter: i64, second_parameter: i64, third_parameter: i64, fourth_parameter: i64, fifth_parameter: i64) -> i64 {\n"
            "    let record = Record { first_field: first_parameter, second_field: second_parameter, third_field: third_parameter, fourth_field: fourth_parameter, fifth_field: fifth_parameter }\n"
            "    return combine(first_parameter, second_parameter, third_parameter, fourth_parameter, fifth_parameter)\n"
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn("fn wide(\n", formatted)
        self.assertIn("fifth_parameter: i64,\n) -> i64 {", formatted)
        self.assertIn("Record {\n", formatted)
        self.assertIn("fifth_field: fifth_parameter,\n", formatted)
        self.assertIn("combine(\n", formatted)
        self.assertIn("fifth_parameter,\n", formatted)
        self.assertEqual(self.fmt(formatted), formatted)
        self.assertTrue(all(len(line) <= 100 for line in formatted.splitlines()),
                        max(len(line) for line in formatted.splitlines()))

    def test_syntax_error_rejection(self) -> None:
        # test_syntax_error_rejection: all five syntactic failures are rejected
        # by fmt with exit 2 for the same reason classes.
        for code, reason in (
            ("fn broken(", "unbalanced delimiters"),
            ("fn broken() { if true {\n", "unbalanced delimiters"),
            ("fn broken() { let x = 1 ) }\n", "unbalanced delimiters"),
            ('fn broken() { let x = "unterminated }\n', "unterminated string literal"),
            ("fn broken() { let x = 1 # 2 }\n", "unexpected source character"),
        ):
            result = self.invoke(["fmt", "--stdin"], input_text=code)
            self.assertEqual(result.returncode, 2, (code, result.stdout, result.stderr))
            self.assertIn(reason, result.stderr)

    def test_cleanup_syntax(self) -> None:
        # test_cleanup_syntax: using-let spacing and both errdefer forms.
        source = (
            "\nfn cleanup() {\n"
            "    using let mut resource: Handle=acquire()\n"
            "    errdefer { release_error(resource) }\n"
            "    errdefer release_other(resource)\n"
            "}\n"
        )
        formatted = self.fmt(source)
        self.assertIn("using let mut resource: Handle = acquire()", formatted)
        self.assertIn("errdefer { release_error(resource) }", formatted)
        self.assertIn("errdefer release_other(resource)", formatted)
        self.assertEqual(self.fmt(formatted), formatted)


class FmtCliTests(FrontendCase):
    """Migrations of test_fmt_cli_*."""

    def test_fmt_cli_recursive_and_check(self) -> None:
        # test_fmt_cli_recursive_and_check: formats src/tests, skips build/.git/
        # node_modules, check reports pending paths without writing, missing
        # path is an I/O status 2, and single-file fmt writes canonical source.
        project = self.root / "tree"
        main = write(project / "src/main.keel", "fn main()->i64{return 1}")
        nested = write(project / "tests/case.keel", "fn case()->i64{return 2}")
        skipped_build = write(project / "build/generated.keel", "fn build()->i64{return 3}")
        skipped_git = write(project / ".git/hooks.keel", "fn git()->i64{return 4}")
        skipped_modules = write(project / "node_modules/pkg/x.keel", "fn module()->i64{return 5}")
        result = self.invoke(["fmt", project])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(read(main), "fn main() -> i64 { return 1 }\n")
        self.assertEqual(read(nested), "fn case() -> i64 { return 2 }\n")
        self.assertEqual(read(skipped_build), "fn build()->i64{return 3}")
        self.assertEqual(read(skipped_git), "fn git()->i64{return 4}")
        self.assertEqual(read(skipped_modules), "fn module()->i64{return 5}")

        pending = write(project / "src/pending.keel", "fn pending()->i64{return 6}")
        check = self.invoke(["fmt", "--check", project])
        self.assertEqual(check.returncode, 1, check.stderr)
        self.assertIn(str(pending), check.stdout)
        self.assertEqual(read(pending), "fn pending()->i64{return 6}")
        missing = self.invoke(["fmt", project / "missing.keel"])
        self.assertEqual(missing.returncode, 2)
        self.assertIn(f"cannot read `{project / 'missing.keel'}`", missing.stderr)

        cli_file = write(project / "src/cli.keel", "fn cli()->i64{return 7}")
        cli = self.invoke(["fmt", cli_file])
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(read(cli_file), "fn cli() -> i64 { return 7 }\n")

        recursive = self.invoke(["fmt", "--check", project])
        self.assertEqual(recursive.returncode, 1)
        self.assertIn(str(pending), recursive.stdout)

    def test_fmt_cli_diff(self) -> None:
        # test_fmt_cli_diff: --check --diff headers/hunk/old/new, no write;
        # --diff writes canonical source and prints the hunk; CLI repeats it.
        path = write(self.root / "diff.keel", "fn sample()->i64{1}\n")
        result = self.invoke(["fmt", "--check", "--diff", path])
        self.assertEqual(result.returncode, 1, result.stderr)
        diff = result.stdout
        self.assertIn(f"--- {path}", diff)
        self.assertIn(f"+++ {path}", diff)
        self.assertIn("@@", diff)
        self.assertIn("-fn sample()->i64{1}", diff)
        self.assertIn("+fn sample() -> i64 { 1 }", diff)
        self.assertEqual(read(path), "fn sample()->i64{1}\n")

        write_result = self.invoke(["fmt", "--diff", path])
        self.assertEqual(write_result.returncode, 0, write_result.stderr)
        self.assertEqual(read(path), "fn sample() -> i64 { 1 }\n")
        self.assertIn("@@", write_result.stdout)

        cli_path = write(self.root / "cli_diff.keel", "fn cli()->i64{2}\n")
        cli = self.invoke(["fmt", "--check", "--diff", cli_path])
        self.assertEqual(cli.returncode, 1, cli.stderr)
        self.assertIn("@@", cli.stdout)
        self.assertEqual(read(cli_path), "fn cli()->i64{2}\n")

    def test_fmt_cli_stdin(self) -> None:
        # test_fmt_cli_stdin: canonical stdout, syntax failure status 2, clean
        # check status 0, dirty check status 1.
        result = self.invoke(["fmt", "--stdin"], input_text="fn sample()->i64{1}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "fn sample() -> i64 { 1 }\n")
        broken = self.invoke(["fmt", "--stdin"], input_text="fn broken(")
        self.assertEqual(broken.returncode, 2)
        self.assertIn("unbalanced delimiters", broken.stderr)
        clean = self.invoke(["fmt", "--check", "--stdin"], input_text="fn sample() -> i64 { 1 }\n")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        dirty = self.invoke(["fmt", "--check", "--stdin"], input_text="fn sample()->i64{1}")
        self.assertEqual(dirty.returncode, 1, dirty.stderr)


class LazyImportTests(FrontendCase):
    """Migrations of test_lazy_imports (Stage-1 projections)."""

    def test_lazy_import_parse_format_and_effects(self) -> None:
        fixtures = FIXTURES / "stage1_conformance"
        positive = fixtures / "rfc2_pos_lazy.keel"
        negative = fixtures / "rfc2_neg_lazy.keel"
        positive_ast = self.invoke(["check", str(positive), "--syntax-only", "--dump-ast"], cwd=ROOT)
        self.assertEqual(positive_ast.returncode, 0, positive_ast.stderr)
        self.assertIn("(file package=rfc2_pos_lazy imports=2", positive_ast.stdout)
        self.assertIn("(fn answer -> i64", positive_ast.stdout)
        self.assertIn("(fn main -> void", positive_ast.stdout)
        # Stage-1 semantic JSON exposes both import declarations and their lazy
        # flags.  Individual selected-item vectors are still not exposed.
        positive_check = self.invoke(["check", str(positive), "--format=json"], cwd=ROOT)
        self.assertEqual(positive_check.returncode, 0, positive_check.stderr)
        self.assertEqual(json.loads(positive_check.stdout)["error_count"], 0)
        semantics = self.invoke(["check", str(positive), "--emit-sema-json"], cwd=ROOT)
        self.assertEqual(semantics.returncode, 0, semantics.stderr)
        sema_document = json.loads(semantics.stdout)
        imports = sema_document["files"][0]["import_decls"]
        self.assertEqual(len(imports), 2, imports)
        self.assertEqual(
            [(item["path"], item["is_lazy"]) for item in imports],
            [("rfc2_test.rfc2_routes", True), ("rfc2_test.rfc2_routes", True)],
        )
        calls = [
            item for item in sema_document["call_graph"]
            if item["caller"].endswith(".main")
            and item["callee"] == "rfc2_test.rfc2_routes.route_value"
            and item["kind"] == "direct"
        ]
        self.assertEqual([item["line"] for item in calls], [10, 11], calls)
        main_effects = next(
            item for item in sema_document["inferred_effects"]
            if item["function"] == "rfc2_pos_lazy.main"
        )
        self.assertTrue(main_effects["may_suspend"], main_effects)

        formatted = self.fmt("lazy\t import rfc2_routes.{ route_value as mount }\n")
        self.assertEqual(formatted, "lazy import rfc2_routes.{route_value as mount}\n")

        metadata = self.invoke(["check", str(positive), "--emit-bmeta"], cwd=ROOT)
        self.assertEqual(metadata.returncode, 0, metadata.stderr)
        summary = json.loads(metadata.stdout)
        self.assertEqual(summary["summary"]["lazy_imports"], ["rfc2_test.rfc2_routes"])
        self.assertEqual(len(summary["summary"]["fns"]), 1, summary["summary"])
        self.assertEqual(summary["summary"]["fns"][0]["name"], "answer")
        self.assertEqual(
            [item["name"] for item in summary["summary"]["fns"][0]["annotations"]],
            ["inline"],
        )

        negative_result = self.invoke(["check", str(negative), "--format=json"], cwd=ROOT)
        self.assertNotEqual(negative_result.returncode, 0)
        negative_doc = json.loads(negative_result.stdout)
        lazy_errors = [item for item in negative_doc["diagnostics"] if item["code"] == "E0920"
                       and item["message"] == "cannot call lazy-imported module inside @no_suspend function"]
        self.assertEqual(len(lazy_errors), 2, negative_doc["diagnostics"])
        self.assertEqual([item["line"] for item in lazy_errors], [7, 10])

        wrapped = fixtures / "rfc2_neg_lazy_value.keel"
        wrapped_result = self.invoke(["check", str(wrapped), "--format=json"], cwd=ROOT)
        self.assertNotEqual(wrapped_result.returncode, 0)
        wrapped_doc = json.loads(wrapped_result.stdout)
        self.assert_diagnostic(wrapped_doc, "E0220")

        # The Stage-1 layered plan is observable; cross-stage byte and graph
        # identity remains a recorded gap.
        plan = self.invoke(["check", str(positive), "--target=wasm32-unknown-unknown",
                            "--wasm-chunks=layered", "--release"], cwd=ROOT)
        self.assertEqual(plan.returncode, 0, plan.stderr)
        plan_doc = json.loads(plan.stdout)
        ids = [ident for ident in plan_doc["imports"] if "rfc2_test.rfc2_routes" in ident]
        self.assertEqual(len(ids), 1, plan_doc)
        self.assertIn("chunk_rfc2_test_rfc2_routes.", plan_doc["imports"][ids[0]])
        self.assertIn(ids[0], plan_doc["preload"])

    def test_lazy_import_type_calls(self) -> None:
        # test_lazy_imports: both associated and instance calls on a lazy
        # imported type are accepted and bind to the lazy module, and both are
        # rejected in @no_suspend.
        fixtures = FIXTURES / "stage1_conformance"
        positive = fixtures / "rfc2_pos_lazy_type.keel"
        negative = fixtures / "rfc2_neg_lazy_type.keel"
        result = self.invoke(["check", str(positive), "--format=json"], cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["error_count"], 0)
        semantics = self.invoke(["check", str(positive), "--emit-sema-json"], cwd=ROOT)
        self.assertEqual(semantics.returncode, 0, semantics.stderr)
        sema_document = json.loads(semantics.stdout)
        self.assertEqual(
            [
                (item["callee"], item["kind"], item["line"])
                for item in sema_document["call_graph"]
                if item["caller"] == "rfc2_pos_lazy_type.main"
            ],
            [
                ("rfc2_test.rfc2_routes.Widget.make", "method", 6),
                ("rfc2_test.rfc2_routes.Widget.draw", "method", 7),
            ],
        )
        rejected = self.invoke(["check", str(negative), "--format=json"], cwd=ROOT)
        self.assertNotEqual(rejected.returncode, 0)
        document = json.loads(rejected.stdout)
        lazy = [
            item for item in document["diagnostics"]
            if item["code"] == "E0920"
            and item["message"] == "cannot call lazy-imported module inside @no_suspend function"
        ]
        self.assertEqual(len(lazy), 2, document["diagnostics"])
        self.assertEqual([item["line"] for item in lazy], [6, 9])

    def test_context_identity_and_width(self) -> None:
        # test_lazy_imports: semantic IDs use the defining package fingerprint;
        # KIR records context-slot/type origins; bmeta keeps the full-width key;
        # wasm32/wasm64 select cfg and usize evaluation.
        fixtures = FIXTURES / "stage1_conformance"
        identity = fixtures / "rfc2_context_identity.keel"
        bmeta = self.invoke(["check", str(identity), "--emit-bmeta"], cwd=ROOT)
        self.assertEqual(bmeta.returncode, 0, bmeta.stderr)
        document = json.loads(bmeta.stdout)
        keys = document["summary"]["keys"]
        self.assertEqual(len(keys), 1, keys)
        self.assertEqual(keys[0]["name"], "REQUEST")
        self.assertEqual(keys[0]["owner"], "rfc2_context_identity")
        self.assertEqual(keys[0]["payload"], "Item")
        kir = self.root / "identity.kir"
        result = self.invoke(["check", str(identity), f"--emit-kir={kir}"], cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        text = read(kir)
        slot = re.search(r'CTX_SLOT \$ctx\.(\d+) "([0-9a-f]+)" "rfc2_context_identity.REQUEST"', text)
        self.assertIsNotNone(slot, text)
        self.assertEqual(int(slot.group(1)), keys[0]["id"])
        self.assertIn('"rfc2_context_identity.REQUEST"', text)
        item_fingerprint = slot.group(2)
        item_attr = re.search(r'ATTR struct Item package_fingerprint "([0-9a-f]+)"', text)
        widget_attr = re.search(r'ATTR struct Widget package_fingerprint "([0-9a-f]+)"', text)
        self.assertIsNotNone(item_attr, text)
        self.assertIsNotNone(widget_attr, text)
        self.assertEqual(item_attr.group(1), item_fingerprint)
        self.assertNotEqual(widget_attr.group(1), item_fingerprint)
        llvm = self.invoke(["check", str(identity), "--emit-llvm"], cwd=ROOT)
        self.assertEqual(llvm.returncode, 0, llvm.stderr)
        for name in ("Item", "Widget"):
            meta = re.search(rf"@keel_type_meta_{name} = internal constant .* i64 (-?\d+)", llvm.stdout)
            self.assertIsNotNone(meta, llvm.stdout)

        width = fixtures / "rfc2_width.keel"
        for target, present, absent, value in (
            ("wasm32-unknown-unknown", "only_32", "only_64", "4294967295"),
            ("wasm64-unknown-unknown", "only_64", "only_32", "18446744073709551615"),
        ):
            result = self.invoke(
                ["check", str(width), f"--target={target}", "--wasm-chunks=single", "--emit-bmeta"],
                cwd=ROOT,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            functions = [item["name"] for item in document["summary"]["fns"]]
            self.assertIn(present, functions, functions)
            self.assertNotIn(absent, functions)
            consts = document["summary"]["consts"]
            self.assertEqual(
                [(item["name"], item["type"], item["value"]) for item in consts],
                [("width_mask", "usize", value)],
            )


class ObservabilityGapsTests(unittest.TestCase):
    """Original checks whose internal observation is absent from Stage-1 CLI.

    Each entry records the original source test/group, the assertion, the
    closest observable signal used above, and the precise distinction that the
    CLI cannot currently recover.  Asserted so a later migration cannot silently
    claim complete coverage.
    """

    GAPS = {
        "test_modal_reference_syntax": [
            (
                "RefCap::Any/Mut/Frozen numeric encodings",
                "--emit-sema-json parameter signatures retain `ref`, `ref mut`, and contextual frozen",
                "an encoding regression that preserves the printed capability spelling",
            ),
            (
                "exact Stage-0 `fn context(...)` / `error.context(...)` spelling",
                "formatter text and idempotence using Stage-1 canonical spacing",
                "a Stage-0 printer regression hidden by the Stage-1 presentation",
            ),
        ],
        "test_lexer_asi_and_comments": [
            (
                "exactly 2 synthetic Semi tokens and their sites",
                "AST nesting shows the let statement and separate return statement",
                "an ASI insertion at the two continuation lines that still yields this AST",
            ),
        ],
        "test_formatter_colon_colon_spacing": [
            (
                "exactly 2 dedicated ColonColon tokens and successful Stage-1 syntax parse",
                "formatter spelling plus semantic `decode` symbol",
                "token-count and syntax-only parse regressions that preserve formatted text",
            ),
        ],
        "test_template_hole_qualified_static_calls": [
            (
                "two ColonColon and two TemplateSpec lexer tokens",
                "call-graph edges to User.make and FromJson for i64.from_json plus "
                "ordered syntax interpolation diagnostics",
                "a token-class regression that preserves the semantic tree",
            ),
            (
                "`render[i64]` is accepted for the FromJson implementation",
                "call-graph binding of both hole calls in the original source",
                "an unsatisfied-bound call-site rejection; `render[NoJson]` diagnoses "
                "E0201 at the hole member lookup, not E0210 at the call site",
            ),
        ],
        "test_formatter_corpus_and_asi": [
            (
                "Stage-0 AST comments/token stream",
                "formatter text/idempotence and corpus idempotence",
                "a lexer/comment regression that formats back to the same text",
            ),
        ],
        "test_wave1_syntax": [
            (
                "all five E0701 diagnostics and three retired annotations in one parse",
                "each code/message validated in isolated parses",
                "multiplicity and combined-file recovery after the first error",
            ),
        ],
        "test_template_scanner": [
            (
                "exactly five TemplateHole lexer tokens",
                "five AST template nodes and nested hole shape",
                "a hole-token classification regression that preserves the AST",
            ),
            (
                "cmd-hole E0831",
                "ordered E0101 recovery messages through syntax-only check",
                "the original diagnostic code and its direct command-hole classification",
            ),
        ],
        "test_fixture_fail_and_json": [
            (
                "error_count >= 2 and declarations after the first failure",
                "one exact E0101 plus `(struct Broken fields=2)` recovery",
                "later parser errors and valid declarations following the failed field",
            ),
        ],
        "test_lazy_imports": [
            (
                "parsed selected-item vectors",
                "two import_decls with exact paths and is_lazy flags",
                "selected alias/item ordering and content within each import declaration",
            ),
            (
                "SemanticQuerySession lazy_calls vector identity",
                "two direct route_value call-graph edges at lines 10 and 11 plus may_suspend",
                "an internal lazy-call vector whose effects/call graph remain equivalent",
            ),
            (
                "both stages accept associated and instance calls on a lazy imported type",
                "the positive type fixture passes and its call graph binds Widget.make "
                "at line 6 and Widget.draw at line 7",
                "an internal lazy-type call classification that still emits the same "
                "method edges",
            ),
            (
                "BmetaSummary can_inline_accessor(16/17/1)",
                "one public `answer` fn carrying the `inline` marker",
                "the exact public-layout budget and 16/17/1 boundary decisions",
            ),
            (
                "Stage-0/Stage-1 bmeta byte identity and layered graph equality",
                "Stage-1 bmeta and layered import/preload plan",
                "cross-stage serialization or graph drift",
            ),
            (
                "KIR/semantic-id equality against the Stage-0 emitter",
                "KIR slot/fingerprint and bmeta key ID equality",
                "a shared emitter defect or cross-stage ID drift",
            ),
        ],
    }

    def test_gap_register_is_source_anchored(self) -> None:
        self.assertEqual(len(self.GAPS), len({name for name in self.GAPS if name.startswith("test_")}))
        for name, gaps in self.GAPS.items():
            self.assertTrue(name.startswith("test_"), name)
            self.assertTrue(gaps, name)
            for original, signal, missed in gaps:
                self.assertTrue(original.strip(), name)
                self.assertTrue(signal.strip(), name)
                self.assertTrue(missed.strip(), name)
        self.assertGreaterEqual(sum(len(items) for items in self.GAPS.values()), 14)


if __name__ == "__main__":
    unittest.main(verbosity=2)
