"""Receiver and closure evaluation, ownership, and caller permissions."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
TRACE = ROOT / "tests/stage1_conformance/kov2109_callable_binding.kova"
HEADER = """@unique
struct Ticket { id: i64 }
impl Ticket {
    fn read(self) -> i64 { return self.id }
    fn finish(move self) -> i64 { return self.id }
    fn noisy(self) { println("effect") }
}
fn run(move cb: once fn() -> i64) -> i64 { return cb() }
"""


def invoke(path, *args):
    return subprocess.run(
        [BIN, *args, path], cwd=path.parent, text=True, capture_output=True,
        timeout=120, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                              KOVA_STD_DIR=str(ROOT / "std")), encoding="utf-8")


class Evaluation(unittest.TestCase):
    def test_receiver_then_arguments_then_body(self):
        reference = ["receiver", "bound", "arg 2", "arg 3", "body",
                     "arg 5", "arg 6", "body"]
        direct = ["receiver", "arg 2", "arg 3", "body"]
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                result = invoke(TRACE, "run", level, "--verify-llvm")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), reference * 2 + direct)

    def test_repeatable_owner_and_once_caller(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.kova"
            path.write_text(HEADER + """fn main() {
    let t = Ticket { id: 7 }
    let f = move || t.read()
    assert(f() == 7)
    assert(f() == 7)
    assert(run(move f) == 7)
    let other = Ticket { id: 9 }
    assert(run(move || other.read()) == 9)
    let last = Ticket { id: 11 }
    let consume = move || last.finish()
    assert(consume() == 11)
    println("done")
}
""", encoding="utf-8")
            result = invoke(path, "run", "-O0", "--verify-llvm")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["done"])


class Permissions(unittest.TestCase):
    def reject(self, body, code, fragment=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.kova"
            path.write_text(HEADER + "fn main() {\nlet t = Ticket { id: 7 }\n" + body + "\n}\n", encoding="utf-8")
            result = invoke(path, "check", "--format=json")
            self.assertEqual(result.returncode, 1, (body, result.stderr))
            diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
            errors = [d for d in diagnostics if d["severity"] == "error"]
            self.assertTrue(any(d["code"] == code and
                                (not fragment or fragment in d["message"])
                                for d in errors), (body, errors))

    def test_read_only_owner_cannot_be_copied(self):
        self.reject("let f = move || t.read()\nlet g = f\ng()", "E0713", "cannot copy")

    def test_transfer_invalidates_owner(self):
        self.reject("let f = move || t.read()\nrun(move f)\nf()", "E0208")

    def test_caller_restriction_and_body_consumption(self):
        for binding in ("let f: once fn() -> i64 = move || t.read()",
                        "let f = move || t.finish()"):
            with self.subTest(binding=binding):
                self.reject(binding + "\nf()\nf()", "E0941")

    def test_borrowed_receiver(self):
        self.reject("let f = || t.read()\nt.finish()\nf()", "E0944")

    def test_lifted_effect(self):
        self.reject("let f: @pure fn() = || t.noisy()", "E0209", "noisy")

    def test_method_reference_is_not_a_field(self):
        self.reject("let f = t.read", "E0204", "read")

    def check(self, source, code=None, fragment=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.kova"
            path.write_text(source, encoding="utf-8")
            result = invoke(path, "check", "--format=json")
            self.assertEqual(result.returncode, int(code is not None),
                             (source, result.stdout, result.stderr))
            if code:
                diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
                self.assertTrue(any(d["severity"] == "error" and d["code"] == code and
                                    (not fragment or fragment in d["message"])
                                    for d in diagnostics), (source, diagnostics))

    def test_package_name_grants_no_call_permissions(self):
        self.check("package std\nfn main() {}", "E0925")
        for arg in ("x", "1"):
            self.check("package app\nfn set(mut n: i64) { n = 2 }\n"
                       "fn main() { let x: i64 = 1; set(" + arg + ") }", "E0203")
        self.check("package app\nfn take[T](move t: T) {}\n"
                   "fn twice[T](move t: T) { take(t); take(t) }", "E0208")

        self.check("package app\nfn take[T](move t: T) {}\n"
                   "fn forward[T](t: T) { take(t) }", "E0713")
        self.check("import std.collections\nfn count(xs: Vec[i64]) -> i64 { return xs.len() }")

    def test_indirect_move_requires_capture_authorization(self):
        self.check("""struct Item { s: String }
fn f(move x: Item) {
    let take = |move v: Item| {}
    let g = || take(x)
    g()
    g()
    let _ = x.s
}
""", "E0960")

    def test_specialized_scalar_capture_requires_mut(self):
        source = """fn assign[T](mut x: T, v: T) { x = v }
fn update[T: Copy](mut x: T, v: T) {
    let mut f = mut || assign(x, v)
    f()
}
fn main() { let mut n: i64 = 1; update[i64](mut n, 2); assert(n == 2) }
"""
        self.check(source, "E0203")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.kova"
            path.write_text(source.replace("assign(x", "assign(mut x"), encoding="utf-8")
            for level in ("-O0", "-O2"):
                with self.subTest(level=level):
                    result = invoke(path, "run", level, "--verify-llvm")
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_environment_field_copy_permissions(self):
        self.check("""fn foo(v: []mut i64) {
    let mut f = move mut || { v[0] = 1 }
    let mut g = f
    g()
    f()
}
""", "E0713")
        self.check("""import std.collections.{Vec}
fn main() {
    let v = Vec[i64].new()
    let f = move || v.len()
    let g = f
    g()
    f()
}
""", "E0713")
        self.check("""fn copy[T: Copy](x: T) -> T { return x }
fn main() {
    let n: i64 = 1
    let f = move || n
    let g = copy(f)
    assert(g() == f())
}
""")

    def test_erased_owner_cannot_satisfy_copy(self):
        prefix = HEADER + "fn copy[T: Copy](x: T) -> T { return x }\n"
        for call in ("copy(f)", "copy[fn() -> i64](f)"):
            self.check(prefix + """fn main() {
    let t = Ticket { id: 7 }
    let f: fn() -> i64 = move || t.read()
    let g = """ + call + """
    g()
    f()
}
""", "E0210")
        self.check(prefix + """fn main() {
    let t = Ticket { id: 7 }
    let f: fn() -> i64 = move || t.read()
    let plain: fn() -> i64 = || 1
    let g = copy(plain)
    assert(f() == f())
    g()
}
""")

    def test_concrete_copy_parameter_rejects_linear_environment(self):
        prefix = HEADER + "fn copy[T: Copy](x: T) -> T { return x }\n"
        for mode in ("move ", ""):
            take = ("fn take(" + mode + "f: fn() -> i64) { "
                    "let _ = copy[fn() -> i64](f) }\n")
            with self.subTest(mode=mode):
                self.check(prefix + take + "fn main() { take(|| 7) }")
                self.check(prefix + take + """fn main() {
    let t = Ticket { id: 7 }
    take(move || t.read())
}
""", "E0202", "non-Copy environment")
                self.check(prefix + take + """fn main() {
    let t = Ticket { id: 7 }
    let f: fn() -> i64 = move || t.read()
    take(move f)
}
""", "E0202", "non-Copy environment")

    def test_concrete_copy_return_and_assignment_reject_linear_environment(self):
        self.check(HEADER + """fn make() -> fn() -> i64 {
    let t = Ticket { id: 7 }
    return move || t.read()
}
""", "E0202", "non-Copy environment")
        self.reject("let mut f: fn() -> i64 = || 0\nf = move || t.read()", "E0202", "non-Copy environment")

    def test_trait_and_dyn_receiver_slots(self):
        for signature in ("[T: Edit](e: T)", "(e: dyn Edit)"):
            source = ("trait Edit { fn set(self, value: i64, mut n: i64) }\n"
                      "fn apply" + signature + " { let mut n: i64 = 0; e.set(1, mut n) }")
            self.check(source)
            self.check(source.replace("1, mut n", "1, n"), "E0203")
