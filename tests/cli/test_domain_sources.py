"""M4 explicit domain forwarding on the default frontend and generated code."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

# kova-proto/examples/manager_forwarding.kova through synchronous release.
SWAP = """import std.mem.{ArenaMgr, ByteSize}
import std.collections.{Vec}

struct Pair[T] { first: T, second: T }

fn swap[T](move p: Pair[T]) -> Pair[T] {
    return Pair[T]{first: move p.second, second: move p.first}
}

fn relay[T](move p: Pair[T], again: bool) -> Pair[T] {
    if again { return relay(move p, false) }
    return swap(move p)
}

fn main() -> i64 {
    let left = ArenaMgr.create(ByteSize.b(4096))
    let right = ArenaMgr.create(ByteSize.b(4096))
    let mut a = Vec[i64].new_in(left)
    let mut b = Vec[i64].new_in(right)
    a.push(17)
    b.push(42)
    let values = Pair[Vec[i64]]{first: move a, second: move b}
    let result = relay(move values, true)
    let used = move result.second
    assert_eq(used[0], 17)
    used.drop()
    left.destroy()
    let kept = move result.first
    let n = kept[0]
    kept.drop()
    right.destroy()
    return n
}
"""

HEADER = "import std.mem.{ArenaMgr, ByteSize}\n"


def main(code, decl=""):
    return HEADER + decl + """
fn main() -> i64 {
    let a = ArenaMgr.create(ByteSize.b(4096))
    let b = ArenaMgr.create(ByteSize.b(4096))
    """ + code + "\n}\n"


class DomainSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "main.kova"
        self.binary = Path(temp.name) / "probe"

    def invoke(self, text, mode, *options):
        self.source.write_text(text)
        return subprocess.run(
            [KOVA, mode, self.source, *options], cwd=self.source.parent,
            capture_output=True, text=True, timeout=180,
            env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"),
                     KOVA_STD_DIR=str(ROOT / "std"), KEEL_FRONTEND_CACHE="0"),
        )

    def rejected(self, text, use):
        result = self.invoke(text, "check", "--format=json")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
        self.assertTrue(diagnostics)
        self.assertEqual({d["code"] for d in diagnostics}, {"E0707"}, diagnostics)
        self.assertTrue(any(use in text.splitlines()[d["line"] - 1] for d in diagnostics), diagnostics)
        self.assertIn("destroyed ArenaMgr", diagnostics[0]["message"])

    def test_swap_and_recursive_relay(self):
        for opt in (0, 2):
            with self.subTest(opt=opt):
                result = self.invoke(SWAP, "build", f"--opt={opt}", "-o", self.binary)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                run = subprocess.run([self.binary], timeout=15)
                self.assertEqual(run.returncode, 42)
        wrong = SWAP.replace("left.destroy()", "right.destroy()").replace(
            "kept.drop()\n    right.destroy()", "kept.drop()\n    left.destroy()"
        )
        self.rejected(wrong, "let kept")
        blocked = self.invoke(wrong, "build", "-o", self.source.parent / "blocked")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("E0707", blocked.stdout + blocked.stderr)
        self.assertFalse((self.source.parent / "blocked").exists())

    def test_branch_join_and_cross_function_release(self):
        choose = """fn choose(a: ArenaMgr, b: ArenaMgr, flag: bool) -> ArenaMgr {
    if flag { return a }
    return b
}
"""
        for arena in ("a", "b"):
            with self.subTest(arena=arena):
                self.rejected(main("let selected = choose(a, b, true)\n    " + arena +
                                   ".destroy()\n    return selected.limit_bytes()", choose), "return selected")
        self.rejected(main("retire(a)\n    return a.limit_bytes()",
                           "fn retire(owner: ArenaMgr) { owner.destroy() }"), "return a.")

    def test_defer_and_disjoint_control_flow(self):
        self.rejected(main("defer { let _ = a.limit_bytes() }\n    a.destroy()\n    return 42"), "defer")
        for code in ("defer a.destroy()\n    return a.limit_bytes()",
                     "if a.limit_bytes() == 42 { a.destroy(); return 42 }\n    return a.limit_bytes()"):
            result = self.invoke(main(code), "check")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_active_manager_cannot_be_retired_by_a_direct_or_hidden_call(self):
        declarations = """import std.text.{copy_string}
fn retire(owner: ArenaMgr) -> String {
    defer owner.destroy()
    return copy_string("allocated before deferred retirement")
}
"""
        for trigger in ("a.destroy()", "println(retire(a))",
                        "with (mem: b) { a.destroy() }", "let close = || a.destroy(); close()"):
            with self.subTest(trigger=trigger):
                self.rejected(main("with (mem: a) { " + trigger + " }\n    return 42", declarations), trigger)
        legal = main("with (mem: a) { println(retire(b)) }\n    a.destroy()\n    return 42", declarations)
        result = self.invoke(legal, "run", "--sanitize=mem")
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)

    def test_returned_alias_observes_callee_defer(self):
        bad = "fn bad(a: ArenaMgr) -> ArenaMgr { defer a.destroy(); return a }"
        self.rejected(main("let v = bad(a)\n    return v.limit_bytes()", bad), "bad(a)")

    def test_rebinding_never_refreshes_existing_aliases(self):
        ops = "value.destroy()\n    value = b\n    "
        good = main("let mut value = a\n    " + ops + "return value.limit_bytes()")
        result = self.invoke(good, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        bad = main("let mut value = a\n    let old = value\n    " + ops + "return old.limit_bytes()")
        self.rejected(bad, "return old")
        loop = main("for i in 0..2 { let arena = ArenaMgr.create(ByteSize.b(256)); "
                    "defer arena.destroy(); let _ = arena.limit_bytes() }\n    return 42")
        for source in (loop, loop.replace("ArenaMgr.create(ByteSize.b(256))", "ArenaMgr.unbounded()")):
            with self.subTest(source=source):
                result = self.invoke(source, "check")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mutual_recursion_and_repeated_allocations(self):
        recursive = """fn one(x: ArenaMgr, y: ArenaMgr, c: bool) -> ArenaMgr {
    if c { return two(x, y, false) }
    return x
}
fn two(x: ArenaMgr, y: ArenaMgr, c: bool) -> ArenaMgr {
    if c { return one(x, y, false) }
    return y
}
"""
        for arena in ("a", "b"):
            self.rejected(main("let used = one(a, b, true)\n    " + arena +
                               ".destroy()\n    return used.limit_bytes()", recursive), "return used")
        distinct = main("let p = make()\n    let q = make()\n    p.destroy()\n    return q.limit_bytes()",
                        "fn make() -> ArenaMgr { return ArenaMgr.create(ByteSize.b(4096)) }")
        result = self.invoke(distinct, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_updated_fields_and_copied_scalar(self):
        row = "struct Row { arena: ArenaMgr, copied: i64 }"
        init = ("let mut row = Row{arena: a, copied: a.limit_bytes()}\n"
                "    row.arena = b\n    b.destroy()\n    ")
        self.rejected(main(init + "return row.arena.limit_bytes()", row), "return row.")
        result = self.invoke(main(init + "return row.copied", row), "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ambient_nested_record_projections_follow_the_selected_manager(self):
        declarations = """struct Pair[T] { live: T, retired: T }
struct Box[T] { inside: T }
fn text() -> String { return "abcdefghijklmnopqrstuvwxyz-index=" + "1234567890" }
fn relay[T](value: T) -> T { return value }
"""
        program = main("""
    let l = with (mem: a) { text() }
    let r = with (mem: b) { text() }
    let pair = Pair[String]{live:l, retired:r}
    let box = Box[Pair[String]]{inside:pair}
    let forwarded = relay(box)
    let copy = with (mem: b) { b.evacuate(box) }
    b.destroy()
    assert_eq(forwarded.inside.live, text())
    a.destroy()
    assert_eq(copy.inside.retired, text())
    assert_eq(copy.inside.live, text())
    return 42
""", declarations)
        for selected in ("r", "pair.retired", "box.inside.retired", "forwarded.inside.retired"):
            with self.subTest(selected=selected):
                self.rejected(program.replace("forwarded.inside.live", selected), "assert_eq(")
        for option in ("--opt=0", "--opt=2", "--sanitize=mem"):
            with self.subTest(option=option):
                result = self.invoke(program, "run", option, "--verify-llvm")
                self.assertEqual(result.returncode, 42, result.stdout + result.stderr)

    def test_public_transfer_example(self):
        doc = ROOT / "docs/architecture/compiler-v051-domain-transfer.md"
        example = doc.read_text().split("```kova\n")[1].split("```")[0]
        result = self.invoke(example, "run", "--verify-llvm", "--sanitize=mem")
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.rejected(example.replace("report.published", "report.scratch"), "report.scratch")
        wrong = example.replace("    defer target.destroy()\n", "").replace(
            "    scratch.destroy()", "    scratch.destroy()\n    target.destroy()")
        self.rejected(wrong, "report.published")

    def test_callee_returns_independent_explicit_and_ambient_fields(self):
        declarations = """struct Work[T] { scratch: String, product: Option[T] }
fn compile(target: ArenaMgr) -> Work[String] {
    let independent = with (mem: target) { "independent string allocation" + "!" }
    return Work[String]{scratch: "ambient string allocation" + "!", product: Some(independent)}
}
"""
        program = main("""
    let result = with (mem: b) {
        let emitted = compile(a)
        emitted.product
    }
    b.destroy()
    let Some(text) = result else { return 1 }
    assert_eq(text, "independent string allocation!")
    a.destroy()
    return 42
""", declarations)
        result = self.invoke(program, "run", "--sanitize=mem")
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.rejected(program.replace("emitted.product", "Some(emitted.scratch)"), "let Some(text)")
        self.rejected(program.replace("b.destroy()", "a.destroy()").replace(
            "a.destroy()\n    return", "b.destroy()\n    return"), "let Some(text)")

    def test_explicit_owner_outlives_a_sibling_allocated_in_scratch(self):
        declarations = """import std.collections.{Vec}
struct Work[T] { scratch: String, product: Option[T] }
fn compile(target: ArenaMgr) -> Work[Vec[i64]] {
    let mut product = Vec[i64].new_in(target)
    product.push(42)
    return Work[Vec[i64]]{scratch: "ambient string allocation" + "!", product: Some(move product)}
}
"""
        program = main("""
    defer a.destroy()
    let result = with (mem: b) {
        let emitted = compile(a)
        move emitted.product
    }
    b.destroy()
    let Some(move xs) = move result else { return 1 }
    return xs[0]
""", declarations)
        result = self.invoke(program, "run", "--sanitize=mem", "--verify-llvm")
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.rejected(program.replace("defer a.destroy()", "defer b.destroy()").replace(
            "\n    b.destroy()", "\n    a.destroy()"), "let Some(move xs)")

    def test_fresh_string_snapshot_uses_the_destination_and_never_a_namesake(self):
        fixture = ROOT / "tests/conformance/text_copy_string.kova"
        text = fixture.read_text()
        result = self.invoke(text, "run", "--sanitize=mem")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        wrong = text.replace("defer destination.destroy()", "defer source.destroy()").replace(
            "\n    source.destroy()", "\n    destination.destroy()")
        self.rejected(wrong, "assert_eq(copy,")
        namesake = main("""
    let original = with (mem: a) { "a long string with content" + "123456" }
    let result = with (mem: b) { User.keel_str_slice_cstr(original, 0, 1) }
    a.destroy()
    assert_eq(result, "123")
    return 42
""", """struct User {}
impl User {
    fn keel_str_slice_cstr(s: String, _a: i64, _b: i64) -> String { return s }
}""")
        self.rejected(namesake, "assert_eq(result,")

    def test_evacuation_destination_has_its_own_retirement(self):
        program = main("""
    let moved = with (mem: a) {
        with (mem: b) {
            let text = "0123456789-abcdefghijklmnopqrstuvwxyz" + "!"
            b.evacuate(text)
        }
    }
    b.destroy()
    assert_eq(moved, "0123456789-abcdefghijklmnopqrstuvwxyz!")
    a.destroy()
    return 42
""")
        result = self.invoke(program, "run", "--sanitize=mem")
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.rejected(program.replace("b.destroy()", "a.destroy()").replace(
            "a.destroy()\n    return", "b.destroy()\n    return"), "assert_eq(moved")

    def test_unbounded_factories_keep_distinct_retirement_origins(self):
        for create in ("let a = ArenaMgr.unbounded()",
                       "let Some(a) = ArenaMgr.try_unbounded() else { return 1 }"):
            with self.subTest(create=create):
                program = HEADER + """fn main() -> i64 {
    """ + create + """
    let b = ArenaMgr.unbounded()
    a.destroy()
    return b.limit_bytes()
}
"""
                self.rejected(program.replace("return b.", "return a."), "return a.")
                result = self.invoke(program, "check")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_pattern_bindings_preserve_explicit_domains(self):
        optional = ("let Some(guard) = ArenaMgr.try_create(ByteSize.b(42)) else { return 0 }\n"
                    "    guard.destroy()\n    return guard.limit_bytes()")
        self.rejected(main(optional), "return guard.")
        saved = ("let source = Some(a)\n    let Some(guard) = source else { return 0 }\n"
                 "    a.destroy()\n    return guard.limit_bytes()")
        self.rejected(main(saved), "return guard.")
        valid = main(saved.replace("a.destroy()", "b.destroy()"))
        result = self.invoke(valid, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_captured_release_occurs_on_invocation(self):
        self.rejected(main("let f = || { a.destroy(); return a.limit_bytes() }\n    return f()"),
                      "return a.limit_bytes()")
        code = "let close = || { a.destroy() }\n    close()\n    return a.limit_bytes()"
        self.rejected(main(code), "return a.")
        safe = main("let close = || { a.destroy() }\n    let copied = a.limit_bytes()\n"
                    "    close()\n    return copied")
        result = self.invoke(safe, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_retiring_input_excludes_aliasing_arguments(self):
        decl = """fn retire(x: ArenaMgr, y: ArenaMgr) -> i64 {
    x.destroy()
    return y.limit_bytes()
}
fn pass_on(x: ArenaMgr, y: ArenaMgr) -> i64 { return retire(x, y) }
"""
        for callee in ("retire", "pass_on"):
            with self.subTest(callee=callee):
                self.rejected(main(f"return {callee}(a, a)", decl), f"return {callee}(a, a)")
                valid = main(f"return {callee}(a, b)", decl)
                result = self.invoke(valid, "check")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_armed_cleanup_counts_as_last_use(self):
        source = """import std.collections.{Vec}
import std.mem.{ArenaMgr, ByteSize}
fn main() {
    let a = ArenaMgr.create(ByteSize.b(4096))
    let mut v = Vec[i64].new_in(a)
    v.push(42)
    a.destroy()
}
"""
        self.rejected(source, "a.destroy()")
        deferred = source.replace("    a.destroy()\n", "").replace(
            "    let mut v", "    defer a.destroy()\n    let mut v"
        )
        result = self.invoke(deferred, "check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_erasure_and_capture(self):
        dyn = """trait Reader { fn read(self) -> i64 }
struct Source { arena: ArenaMgr }
impl Reader for Source { fn read(self) -> i64 { return self.arena.limit_bytes() } }
"""
        self.rejected(main("let f: dyn Reader = Source{arena: a}\n    a.destroy()\n    return f.read()", dyn),
                      "return f.")
        self.rejected(main("let f = || a.limit_bytes()\n    a.destroy()\n    return f()"), "return f()")
        self.rejected(main("a.destroy()\n    let f = || a.limit_bytes()\n    return f()"), "let f")


if __name__ == "__main__":
    unittest.main()
