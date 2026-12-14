"""Regression coverage for KOV-1478 through the public compiler CLI."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

from tests.migrated_l3.compiler_sidecar import stage_distribution_compiler


ROOT = Path(__file__).resolve().parents[2]
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE_SUFFIX}")).resolve()
TUPLE_FIXTURE = ROOT / "tests/conformance/tuple_patterns_and_let_else.kova"


class FrontendParityTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-frontend-parity-", ignore_cleanup_errors=os.name == "nt")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.compiler = KOVA
        self.env = {**os.environ, "KEEL_CACHE_DIR": str(self.directory / "cache")}

    def use_bundled_copy_budget(self):
        distribution = self.directory / "distribution"
        self.compiler = stage_distribution_compiler(KOVA, distribution)
        self.directory = distribution / "std"
        self.directory.mkdir()
        self.env.update(KEEL_INSTALLED_ROOT=str(distribution),
                        KEEL_STD_DIR=str(self.directory), KOVA_STD_DIR=str(self.directory))

    def source(self, code, name="main.kova"):
        path = self.directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(code).lstrip(), encoding="utf-8")
        return path

    def invoke(self, *args, status=0):
        result = subprocess.run(
            [str(self.compiler), *map(str, args)], cwd=self.directory, env=self.env,
            capture_output=True, encoding="utf-8", timeout=120, check=False,
        )
        self.assertEqual(result.returncode, status, f"{args}\n{result.stdout}\n{result.stderr}")
        return result.stdout

    def reject(self, code, diagnostic):
        output = self.invoke("check", self.source(code), "--format=json", status=1)
        diagnostics = json.loads(output)["diagnostics"]
        errors = [item for item in diagnostics if item["severity"] == "error"]
        self.assertIn(diagnostic, [item["code"] for item in errors], diagnostics)
        return next(item["message"] for item in errors if item["code"] == diagnostic)

    def parity(self, path, *ast_fragments):
        self.invoke("check", path)
        self.invoke("check", path, "--syntax-only")
        ast = self.invoke("check", path, "--dump-ast")
        for fragment in ast_fragments:
            self.assertIn(fragment, ast)

    def test_irrefutable_let_else(self):
        for declaration in (
            "let binding = x else { return -1 }",
            "let (a, b) = (x, x) else { return -1 }",
            "let true | false = flag else { return -1 }",
        ):
            with self.subTest(declaration=declaration):
                self.reject(f"fn f(x: i64, flag: bool) -> i64 {{ {declaration}; return x }}", "E0847")
        self.reject("fn f(x: Option[i64]) { let Some(v) = x else {} }", "E0844")

    def test_refutable_tuple_let_else(self):
        for element_type, pattern in (("bool", "true"), ("bool", "false"), ("Option[i64]", "None")):
            with self.subTest(pattern=pattern):
                self.parity(self.source(f"""
                    fn f(x: ({element_type}, i64)) {{
                        let ({pattern}, n) = x else {{ return }}
                        assert_eq(n, n)
                    }}
                    """))
        self.source("""
            package dep
            pub enum Choice { Empty, Number(i64) }
            """, "dep.kova")
        self.parity(self.source("""
            package app
            import dep.{Choice}
            fn f(x: (Choice, i64)) {
                let (Choice.Empty, n) = x else { return }
                assert_eq(n, n)
            }
            """))

    def test_array_queries_preserve_receiver_evaluation(self):
        path = self.source("""
            fn make_arr() -> [2]i64 { println("array"); return [1, 2] }
            fn make_empty() -> [0]i64 { println("empty"); return [] }
            fn main() {
                assert_eq(make_arr().len(), 2)
                assert(!make_arr().is_empty())
                assert_eq(make_empty().len(), 0)
                assert(make_empty().is_empty())
                if false && make_arr().is_empty() { assert(false) }
                if true || make_empty().len() == 0 {} else { assert(false) }
            }
            """)
        for opt in (0, 2):
            with self.subTest(opt=opt):
                output = self.invoke("run", path, f"--opt={opt}")
                self.assertEqual(output.splitlines(), ["array", "array", "empty", "empty"])

    def test_parenthesized_struct_literals(self):
        path = self.source("""
            struct View { a: i64 }
            fn make_a() -> i64 { return 5 }
            fn main() {
                let v = ((View { a: 1 }))
                let mut field = (View { a: make_a() }).a
                field += 1
                assert_eq(v.a + field, 7)
            }
            """)
        self.parity(path, "(struct_lit View")
        self.invoke("run", path)

    def test_syntax_only_and_ast_parse_current_syntax(self):
        cases = (
            ("fn f(x: Option[i64]) -> Option[i64] { return Some(x?) }", "(try (ident x))"),
            ("struct Pt { x: i64 }\nfn f(p: Option[Pt]) -> Option[i64] { return p?.x }", "(optional_field .x"),
            (
                "fn f() -> i64 { let x = ((1, 2), 3, 4); return x.0.1 + x.2 }",
                "(tuple", "(field .1 (field .0 (ident x)))", "(field .2 (ident x))",
            ),
            ("struct Pt { x: i64, y: i64 }\nfn f(x: i64, y: i64) -> Pt { return Pt { x, y } }", "(x (ident x))", "(y (ident y))"),
            ("fn f(x: Option[i64]) { while let Some(n) = x { assert_eq(n, n); break } }", "(while (let"),
        )
        for snippet, *fragments in cases:
            with self.subTest(snippet=snippet):
                self.parity(self.source(snippet), *fragments)

    def test_single_shorthand_field_in_match_subject(self):
        self.parity(self.source("""
            struct Wrap { flag: bool }
            fn f(flag: bool) -> i64 {
                return match Wrap { flag } { _ => 0 }
            }
            """), "(match (struct_lit Wrap (flag (ident flag))) (arm (int 0)))")
        self.parity(self.source("""
            struct Wrap { flag: bool }
            fn f(flag: bool) -> i64 {
                return match Wrap { flag }.flag { true => 1, false => 0 }
            }
            """), "(match (field .flag (struct_lit Wrap (flag (ident flag))))")

    def test_build_script_uses_current_operators(self):
        self.source('Mod { name: "parity" }\n', "mod.kova")
        self.source("fn main() { println(\"build parity\") }\n", "src/main.kova")
        self.source("""
            fn build(move mut b: Build) {
                let enabled = b.option[bool]("enabled", "build the app") ?? true
                if enabled {
                    let app = b.add_exe("par" + "ity", b.path("src/main.kova"))
                    b.default_step(app)
                }
            }
            """, "build.kova")
        executable = self.directory / f"parity{EXE_SUFFIX}"
        self.invoke("build", self.directory, "-o", executable)
        result = subprocess.run([str(executable)], capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(result.stdout.strip(), "build parity")

    def test_shorthand_copy_budget_is_identical_to_explicit_field(self):
        self.use_bundled_copy_budget()
        for fields in ("big", "big: big"):
            with self.subTest(fields=fields):
                message = self.reject(self.copy_source("16", fields), "E0956")
                self.assertIn("implicit value copy of `Big` (32 bytes)", message)
                self.invoke("check", self.source(self.copy_source("32", fields)))
        self.invoke("check", self.source(self.copy_source("16", "big: move big")))

    def test_tuple_destructuring_copy_budget(self):
        self.use_bundled_copy_budget()
        for pattern in ("(a, b)", "((a, b))", "(a, b,)"):
            with self.subTest(pattern=pattern):
                source = f"""
                    @max_copy_bytes(0)
                    fn f(x: (i64, i64)) -> i64 {{ let {pattern} = x; return a + b }}
                    """
                message = self.reject(source, "E0956")
                self.assertIn("(16 bytes) exceeds `@max_copy_bytes(0)`", message)
                self.invoke("check", self.source(source.replace("@max_copy_bytes(0)", "@max_copy_bytes(16)")))

    @staticmethod
    def copy_source(budget, fields="big"):
        return f"""
            struct Big {{ a: i64, b: i64, c: i64, d: i64 }}
            struct Wrap {{ big: Big }}
            @max_copy_bytes({budget})
            fn wrap(big: Big) -> i64 {{ return (Wrap {{ {fields} }}).big.a }}
            """

    def test_malformed_copy_budget(self):
        self.use_bundled_copy_budget()
        for argument in ("", "-1", '"16"', "1 + 2", "16, 32", "unknown: 16", "9223372036854775808"):
            with self.subTest(argument=argument):
                self.reject(self.copy_source(argument, "big: move big"), "E0803")
        for argument in ("0", "bytes: 3_2", "limit: 32,", "9223372036854775807"):
            with self.subTest(argument=argument):
                self.invoke("check", self.source(self.copy_source(argument, "big: move big")))

    def test_tuple_patterns_and_loop_binding_types(self):
        self.parity(TUPLE_FIXTURE, "(while (let", "(match ")
        self.invoke("run", TUPLE_FIXTURE)
        message = self.reject("""
            struct Pair { first: i64, second: i64 }
            struct Items {}
            impl Items {
                fn iter_len(self) -> i64 { return 1 }
                fn iter_get(self, index: i64) -> Pair { return Pair { first: index, second: index } }
            }
            fn main() { for (a, b) in Items {} {} }
            """, "E0202")
        self.assertIn("loop destructuring requires a two-element tuple", message)
        message = self.reject("fn f(x: (i64, i64)) { if let (a, b, c) = x {} }", "E0844")
        self.assertIn("tuple pattern expects 2 elements, got 3", message)
        self.reject("fn f(x: (i64, i64)) { let (a, b) = x else { return } }", "E0847")
        self.reject("fn f(x: (bool, i64)) -> i64 { return match x { (true, a) => a } }", "E0846")


if __name__ == "__main__":
    unittest.main()
