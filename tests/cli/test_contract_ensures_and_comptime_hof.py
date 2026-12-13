"""Typed contract and static comptime aspect coverage at the CLI boundary."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()
FIXTURE = ROOT / "tests/conformance/comptime_hof_aspect_modal_effects.kova"
FACTORY = """@pure
comptime fn aspect_factory() -> ComptimeClosure {
    return static_closure(hook)
}
"""


class ContractsAndStaticAspectTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-contract-aspect-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.env = {**os.environ, "KEEL_FRONTEND_CACHE": "0", "KEEL_CGU_COUNT": "1"}

    def source(self, text):
        path = self.directory / "application.kova"
        path.write_text(text, encoding="utf-8")
        return path

    def invoke(self, *args, status=0):
        result = subprocess.run(
            [COMPILER, *args], cwd=self.directory, env=self.env,
            capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_contracts_resolve_locals_and_pure_helpers(self):
        source = self.source("""@pure
@no_suspend
fn valid(n: i64) -> bool { return n >= 0 }

@invariant(valid(self.value))
struct Order { value: i64 }

impl Order {
    @requires(valid(self.value) && valid(delta))
    @ensures(valid(result) && result == old(self.value) + old(delta))
    @invariant(valid(self.value))
    fn total(self, delta: i64) -> i64 {
        let mut n = 0
        @loop_invariant(valid(n) && n <= delta)
        while n < delta { n += 1 }
        return self.value + n
    }
}

fn main() -> i64 {
    let order = Order { value: 2 }
    if let Err(_) = order.validate() { return 1 }
    return order.total(3) - 5
}
""")
        analysis = self.directory / "analysis.json"
        self.invoke("check", source, f"--emit-analysis={analysis}")
        document = json.loads(analysis.read_text())
        self.assertIs(document["has_todo"], False)
        functions = document["functions"]
        total = next(fn for fn in functions if fn["name"] == "total")
        clauses = {entry["name"]: entry["typed_expr"] for entry in total["annotations"]}
        self.assertEqual(clauses["requires"][:2], ["bin", "&&"])
        self.assertIn(["old", ["var", "delta"]], clauses["ensures"][3][3])
        self.assertEqual(clauses["invariant"][0], "call")
        loop = next(stmt for stmt in total["kir_body"] if stmt[0] == "WHILE")
        self.assertEqual(loop[-1][0]["name"], "loop_invariant")
        self.assertEqual(loop[-1][0]["typed_expr"][:2], ["bin", "&&"])
        self.invoke("run", source)

    def test_contracts_reject_non_boolean_and_impure_expressions(self):
        cases = [
            ("requires", "x", "boolean expression"),
            ("requires", "valid(true)", "type mismatch"),
            ("requires", "result == 0", "result"),
            ("ensures", "old(result) == 0", "result"),
            ("requires", "old(x) == 0", "ensures"),
            ("requires", "x = 4", "pure expression"),
            ("requires", "x += 4", "pure expression"),
            ("requires", "{ let n = x; n == 0 }", "pure expression"),
            ("requires", "while x < 3 { }", "pure expression"),
            ("ensures", "fallible(x)? == 0", "pure expression"),
            ("requires", "impure(x)", "E0988"),
        ]
        for clause, expression, diagnostic in cases:
            with self.subTest(expression=expression):
                source = self.source(f"""\
@pure
@no_suspend
fn valid(value: i64) -> bool {{ return value >= 0 }}
fn impure(value: i64) -> bool {{ return value == 0 }}
fn fallible(value: i64) -> Result[i64, String] {{ return Ok(value) }}
@{clause}({expression})
fn target(x: i64) -> i64 {{ return x }}
""")
                result = self.invoke("check", source, status=1)
                self.assertIn(diagnostic, result.stderr)

    def test_old_reads_parameters_including_result_in_a_void_function(self):
        source = self.source("""\
@ensures(old(result) == old(x))
fn target(result: i64, x: i64) {}
""")
        analysis = self.directory / "analysis.json"
        self.invoke("check", source, f"--emit-analysis={analysis}")
        functions = json.loads(analysis.read_text())["functions"]
        target = next(fn for fn in functions if fn["name"] == "target")
        self.assertEqual(target["annotations"][0]["typed_expr"], [
            "bin", "==", ["old", ["var", "result"]], ["old", ["var", "x"]],
        ])

    def test_range_for_exports_its_typed_loop_invariant(self):
        source = self.source("""\
fn target() -> i64 {
    let mut n = 0
    @loop_invariant(n <= 2)
    for i in 0..2 { n += 1 }
    return n
}
""")
        analysis = self.directory / "analysis.json"
        self.invoke("check", source, f"--emit-analysis={analysis}")
        functions = json.loads(analysis.read_text())["functions"]
        target = next(fn for fn in functions if fn["name"] == "target")
        loop = next(stmt for stmt in target["kir_body"] if stmt[0] == "FOR")
        self.assertEqual(loop[-1][0]["name"], "loop_invariant")
        self.assertEqual(loop[-1][0]["typed_expr"][:2], ["bin", "<="])

    def test_contract_specialization_survives_contract_arena_teardown(self):
        source = self.source("""\
@pure
@no_suspend
fn identity[T](value: T) -> T { return value }

@requires(identity[i64](x) == x)
fn target(x: i64) -> i64 { return identity(x) }

fn main() -> i64 { return target(7) - 7 }
""")
        analysis = self.directory / "analysis.json"
        self.invoke("check", source, f"--emit-analysis={analysis}")
        target = next(fn for fn in json.loads(analysis.read_text())["functions"] if fn["name"] == "target")
        self.assertEqual(target["annotations"][0]["typed_expr"][2][0], "call")
        self.invoke("run", source)

    def test_mutable_and_unique_arguments_are_forwarded(self):
        self.invoke("check", FIXTURE)
        self.invoke("run", FIXTURE)

    def test_contracts_reject_callbacks_without_proven_pure_targets(self):
        for clause in ("requires", "ensures", "invariant", "loop_invariant"):
            with self.subTest(clause=clause):
                if clause == "loop_invariant":
                    source = self.source("""\
fn target(cb: fn() -> bool) {
    @loop_invariant(cb())
    while false {}
}
""")
                else:
                    source = self.source(f"@{clause}(cb())\nfn target(cb: fn() -> bool) {{}}\n")
                result = self.invoke("check", source, status=1)
                self.assertIn("E0988", result.stderr)

    def test_loop_contract_accepts_callback_bound_to_a_pure_function(self):
        source = self.source("""\
@pure
@no_suspend
fn valid() -> bool { return true }

fn target() {
    let cb = valid
    @loop_invariant(cb())
    while false {}
}
""")
        self.invoke("check", source)

    def test_unique_cannot_be_consumed_by_both_hook_and_body(self):
        source = self.source("""@unique
struct Ticket { value: i64 }
fn hook(move ticket: Ticket) {
    let Ticket { value } = move ticket
    assert_eq(value, 1)
}
""" + FACTORY + """@aspect(aspect_factory())
fn target(move ticket: Ticket) -> Ticket { return move ticket }
""")
        result = self.invoke("check", source, status=1)
        self.assertIn("E0208", result.stderr)

    def test_wrapper_effects_are_checked(self):
        cases = [
            ("no_alloc", 'let message = f"number {17}"\n    assert(message.len() > 0)', "E0219"),
            ("no_suspend", "unsafe { keel_coro_yield() }", "E0220"),
        ]
        for guarantee, body, diagnostic in cases:
            with self.subTest(guarantee=guarantee):
                source = self.source(
                    'extern "C" fn keel_coro_yield()\n'
                    + f"fn hook() {{\n    {body}\n}}\n"
                    + FACTORY
                    + f"@aspect(aspect_factory())\n@{guarantee}\nfn target() {{}}\n"
                )
                result = self.invoke("check", source, status=1)
                self.assertIn(diagnostic, result.stderr)

    def test_runtime_closure_and_factory_escape_are_rejected(self):
        source = self.source("""@pure
comptime fn heap_closure(n: i64) -> ComptimeClosure {
    return |value: i64| value + n
}
@aspect(heap_closure(2))
fn target() {}
""")
        self.assertIn("E0811", self.invoke("check", source, status=1).stderr)
        source = self.source("fn hook() {}\n" + FACTORY + "fn target() { aspect_factory() }\n")
        self.assertIn("cannot escape", self.invoke("check", source, status=1).stderr)

    def test_inner_retains_original_dwarf_locations(self):
        source = self.source("fn hook() {}\n" + FACTORY + """@aspect(aspect_factory())
fn target(x: i64) -> i64 {
    let shifted = x + 2
    return shifted * 3
}
fn main() -> i64 { return target(1) - 9 }
""")
        self.env["KEEL_KIR_LOCS"] = "1"
        ir = self.invoke("check", source, "--emit-llvm", "--opt=0").stdout
        scope = re.search(r'^(!\d+) = distinct !DISubprogram\(name: "target\$inner"', ir, re.M)
        self.assertIsNotNone(scope, ir)
        for marker in ("let shifted", "return shifted"):
            line = next(i for i, text in enumerate(source.read_text().splitlines(), 1) if marker in text)
            self.assertRegex(ir, rf"!DILocation\(line: {line}, [^\n]*scope: {scope[1]}\b")

    def test_filtered_analysis_exports_aspect_inner_signature_and_body(self):
        source = self.source("fn hook() {}\n" + FACTORY + """@aspect(aspect_factory())
@ensures(result == x)
fn target(x: i64) -> i64 { return x }
""")
        analysis = self.directory / "analysis.json"
        self.invoke("check", source, f"--emit-analysis={analysis}", "--analysis-filter=ensures")
        data = json.loads(analysis.read_text())
        self.assertEqual([fn["name"] for fn in data["functions"]], ["target"])
        inner = next(symbol for symbol in data["symbols"] if symbol["link_name"] == "target$inner")
        self.assertEqual([(p["name"], p["type_ref"]) for p in inner["params"]], [("x", "i64")])
        self.assertEqual(inner["return_type_ref"], "i64")
        self.assertIn(["RET", ["var", "x"]], inner["kir_body"])

    def test_mutable_aspect_inner_retains_original_dwarf_locations(self):
        source = self.source("fn hook() {}\n" + FACTORY + """@aspect(aspect_factory())
fn target(mut x: i64) -> i64 {
    let increment = x + 2
    x = increment * 3
    return x
}
fn main() -> i64 {
    let mut x = 1
    return target(mut x) - 9
}
""")
        self.env["KEEL_KIR_LOCS"] = "1"
        ir = self.invoke("check", source, "--emit-llvm", "--opt=0").stdout
        scope = re.search(r'^(!\d+) = distinct !DISubprogram\(name: "target\$inner\.\$mut"', ir, re.M)
        self.assertIsNotNone(scope, ir)
        body = re.search(rf"^define [^\n]+ !dbg {scope[1]}\b[^\n]*\n(.*?)^}}", ir, re.M | re.S)
        self.assertIsNotNone(body, ir)
        for marker in ("let increment", "x = increment", "return x"):
            line = next(i for i, text in enumerate(source.read_text().splitlines(), 1) if marker in text)
            locations = re.findall(rf"^(!\d+) = !DILocation\(line: {line}, [^\n]*scope: {scope[1]}\b", ir, re.M)
            self.assertTrue(any(re.search(rf"!dbg {location}\b", body[1]) for location in locations), marker)
