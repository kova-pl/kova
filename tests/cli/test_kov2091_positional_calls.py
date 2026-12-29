"""KOV-2091. Check source positions against user slots, including erased calls."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
API = """
pub struct Item { pub value: i64 }
impl Item {
    pub fn sum(self, right: i64, left: Option[i64]) -> i64 {
        return self.value + right + (left ?? 0)
    }
    pub fn build(x: Item, y: i64) -> i64 { return x.value + y }
}
pub fn set(mut x: i64, y: i64) { x = y }
pub fn take(move mut x: String) -> String { x = x + "!"; return x }
"""
TRAIT = "trait Op { fn apply(self, n: i64, y: Option[i64]) -> i64 }\n"


class PositionalCalls(unittest.TestCase):
    def check(self, source, code=None, message="", provider=None):
        with tempfile.TemporaryDirectory(prefix="kov2091-") as tmp:
            root = Path(tmp)
            if provider:
                (root / "api").mkdir()
                (root / "api/api.kova").write_text("package api\n" + provider, encoding="utf-8")
            main = root / "main.kova"
            main.write_text("package main\n" + source + "\n", encoding="utf-8")
            proc = subprocess.run(
                [str(KOVA), "check", str(main), "--format=json"], cwd=root,
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                         KOVA_NO_CACHE="1"), capture_output=True, text=True, timeout=90, encoding="utf-8")
            output = proc.stdout + proc.stderr
            if code is None:
                self.assertEqual(proc.returncode, 0, output)
                return
            self.assertNotEqual(proc.returncode, 0, output)
            errors = [d for target in json.loads(proc.stdout)["targets"] for d in target["diagnostics"]
                      if d["severity"] == "error" and d["code"] == code and message in d["message"]]
            self.assertTrue(any(Path(d["file"]).resolve() == main.resolve() and
                                d["line"] == len(source.rstrip().splitlines()) + 1 and d["col"] > 0
                                for d in errors), output)

    def run_program(self, source):
        with tempfile.TemporaryDirectory(prefix="kov2091-") as tmp:
            main = Path(tmp) / "main.kova"
            main.write_text("package main\n" + source, encoding="utf-8")
            proc = subprocess.run(
                [str(KOVA), "run", str(main)], cwd=tmp, capture_output=True, text=True, timeout=180,
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                         KOVA_NO_CACHE="1"), encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_large_copy_snapshot(self):
        self.run_program("""
struct Wide { a: i64, b: i64, c: i64 }
fn update(mut x: Wide, snapshot: Wide) -> i64 {
    x.a = 99
    return snapshot.a
}
fn main() -> i64 {
    let mut x = Wide { a: 1, b: 2, c: 3 }
    assert(update(mut x, x) == 1)
    assert(x.a == 99)
    return 0
}
""")

    def test_explicit_copy_is_not_destructive(self):
        prefix = ("fn update(mut dst: i64, move snapshot: i64) { dst = snapshot }\n"
                  "fn id(move n: i64) -> i64 { return n }\n")
        for arg in ("n", "move n", "id(move n)"):
            self.check(prefix + "fn ok(mut n: i64) { update(mut n, " + arg + ") }")

    def test_projection_transfers(self):
        prefix = "struct Box { value: String, other: String }\nfn take(move s: String) {}\n"
        self.check(prefix + "fn bad(b: Box) { take(b.value) }", "E0713")
        self.check(prefix + "fn bad(move b: Box) { take(b.value); take(b.value) }", "E0208")
        self.check(prefix + "fn ok(move b: Box) { take(b.value); take(b.other) }")
        self.check(prefix + "fn bad(xs: []String) { take(xs[0]) }", "E0713")

        # SDK record snapshots must not turn string-bearing user records into Copy.
        self.check("import std.fs.{write_bytes}\nfn ok() {}")
        record = "struct Entry { name: String, kind: i64 }\nfn store(move e: Entry) {}\n"
        self.check(record + "fn bad(e: Entry) { store(e) }", "E0713")
        self.check(record + "fn bad(xs: []Entry) { store(xs[0]) }", "E0713")

    def test_closure_modes(self):
        for mode in ("move", "move mut"):
            start = 'fn test() { let take = |' + mode + ' x: String| {}; let s = "abc"; '
            self.check(start + "take(s) }")
            self.check(start + "take(s); take(s) }", "E0208")
            self.check(start + "let f: fn(String) -> void = take }", "E0202")
        prefix = "fn test() { let change = |mut x: i64| { x = 2 }; let mut n: i64 = 1; "
        self.check(prefix + "change(n) }", "E0203")
        self.check(prefix + "change(mut n) }")

    def test_copy_array_literal_has_private_storage(self):
        prefix = "fn set(mut a: [2]i64) { a[0] = 1 }\n"
        self.check(prefix + "fn ok() { set([0; 2]) }")
        self.check(prefix + "fn bad() { let a: [2]i64 = [0; 2]; set(a) }", "E0203")
        self.check(prefix + "fn bad() { set(mut [0; 2]) }", "E0203")

    def test_generic_mut_requires_explicit_place(self):
        prefix = "fn assign[T](mut x: T, value: T) { x = value }\n"
        self.check(prefix + "fn forward[T](mut x: T, value: T) { assign(x, value) }",
                   "E0203", "argument 1")
        self.check(prefix + "fn forward[T](mut x: T, value: T) { assign(mut x, value) }\n"
                   "fn ok(mut x: i64) { forward[i64](mut x, 3) }")

    def test_receiver_role(self):
        prefix = API + "fn make_item() -> Item { return Item { value: 1 } }\n"
        # KOV-2103 accepts explicit self and associated calls through values.
        for call in ("Item.sum(x, 2, None)", "make_item().build(x, 2)"):
            self.check(prefix + "fn ok(x: Item) { let _ = " + call + " }")
            self.check(prefix + "fn bad(x: Item) { let _ = " + call.replace("2", "false") + " }",
                       "E0202", "expects")
        self.check("trait Make { fn make() -> i64 }\nfn bad[T: Make](x: T) { let _ = x.make() }",
                   "E0202", "receiver")

    def test_instantiated_bounds(self):
        trait = "trait Sink[A] { fn put(self, value: A) }\n"
        prefix = trait + "fn test[T: Sink[i64]](x: T) { x.put("
        self.check(prefix + "1) }")
        self.check(prefix + "false) }", "E0202", "argument 1")
        self.check(trait + "fn bad[T: Sink[i64] + Sink[bool]](x: T) { x.put(1) }",
                   "E0202", "ambiguous")
        self.check("trait Factory[A] { fn make(x: A) -> Self }\n"
                   "fn bad[T: Factory[i64]]() -> T { return T.make(false) }", "E0202", "argument 1")

    def test_from_requires_trait_evidence(self):
        prefix = "struct S {}\ntrait From[A] { fn from(x: A) -> Self }\n"
        impl = "impl From[i64] for S { fn from(x: i64) -> S { return S {} } }\n"
        other = "impl From[bool] for S { fn from(x: bool) -> S { return S {} } }\n"
        for pair in (impl + other, other + impl):
            self.check(prefix + pair + "fn ok() { let _ = S.from(true); let _ = S.from(1) }")
        self.check(prefix + impl + "trait Other { fn from(x: bool) -> Self }\n"
                   "impl Other for S { fn from(x: bool) -> S { return S {} } }\n"
                   "fn bad() { let _ = S.from(1) }", "E0202", "ambiguous")

    def test_from_ignores_same_named_blanket_impl(self):
        provider = """pub trait From[A] { fn from(x: A) -> Self }
pub struct S {}
impl From[i64] for S { fn from(x: i64) -> S { return S {} } }
impl From[bool] for S { fn from(x: bool) -> S { return S {} } }
"""
        # T is not S during owner lookup, but its blanket head matches S on rescan.
        prefix = """import api.{S}
trait From[A] { fn from(x: A) -> Self }
impl[T] From[String] for T { fn from(x: String) -> T { while true {} } }
"""
        self.check(prefix + "fn ok() -> S { return S.from(true) }", provider=provider)
        self.check(prefix + 'fn bad() { let _ = S.from("foreign") }',
                   "E0202", "ambiguous", provider)

    def test_trait_modes_beyond_mask(self):
        params = "".join(f"p{i}: i64, " for i in range(1, 64))
        trait = "pub trait Wide { fn apply(self, " + params + "mut n: i64, move s: String) }\n"
        for remote in (False, True):
            prefix = ("import api.{Wide}\n" if remote else trait) + (
                'fn test[T: Wide](x: T) { let mut n: i64 = 0; let s = "s"; x.apply(' + "1, " * 63)
            for tail, code in [("mut n, s) }", None), ("n, s) }", "E0203"),
                               ("mut n, s); let _ = s }", "E0208")]:
                with self.subTest(remote=remote, tail=tail):
                    self.check(prefix + tail, code, "argument 64" if code == "E0203" else "",
                               trait if remote else None)

    def test_packages(self):
        for remote in (False, True):
            header = "import api.{Item, set, take}\n" if remote else API
            for body, code, message in [
                ("set(mut n, x.sum(2, None)); let _ = Item.build(x, n)", None, ""),
                ("let _ = x.sum(2)", "E0202", "expects 2 arguments"),
                ("let _ = x.sum(false, None)", "E0202", "argument 1"),
                ("let _ = Item.build(x, false)", "E0202", "argument 2"),
                ("set(mut n, mut n)", "E0203", "argument 2"),
                ('let s = "a"; let _ = take(s); let _ = take(s)', "E0208", "moved"),
            ]:
                with self.subTest(remote=remote, body=body):
                    self.check(header + "fn main() { let mut n: i64 = 1; let x = Item { value: 3 }; " +
                               body + " }", code, message, API if remote else None)

    def test_trait_and_dyn(self):
        for receiver in ("fn use_op[T: Op](x: T)", "fn use_op(x: dyn Op)"):
            for args, message in [("1, None", ""), ("1", "expects 2 arguments"),
                                  ("1, None, 3", "expects 2 arguments"), ("true, None", "argument 1"),
                                  ("1, false", "argument 2")]:
                with self.subTest(receiver=receiver, args=args):
                    self.check(TRAIT + receiver + " -> i64 { return x.apply(" + args + ") }",
                               "E0202" if message else None, message)

    def test_static_trait_and_ambiguity(self):
        prefix = "trait Make { fn make(x: i64) -> Self }\nfn build[T: Make]() -> T { return T.make("
        self.check(prefix + "1) }")
        self.check(prefix + ") }", "E0202", "expects 1 argument")
        self.check(prefix + "false) }", "E0202", "argument 1")
        self.check(TRAIT + "trait Other { fn apply(self, x: i64) -> i64 }\n"
                   "fn bad[T: Op + Other](v: T) -> i64 { return v.apply(1) }",
                   "E0202", "ambiguous")

    def test_indirect_slots(self):
        for header, name in [
            ("fn invoke(f: fn(i64, Option[i64]) -> i64) -> i64 { ", "f"),
            ("struct Box { f: fn(i64, Option[i64]) -> i64 }\nfn invoke(b: Box) -> i64 { ", "b.f"),
            ("fn invoke() -> i64 { let f = |n: i64, y: Option[i64]| -> i64 { return n }; ", "f"),
        ]:
            for args, code, message in [
                ("n, None", None, ""), ("n", "E0202", "expects 2 arguments"),
                ("n, None, n", "E0202", "expects 2 arguments"),
                ("false, None", "E0202", "argument 1"), ("mut n, None", "E0203", "argument 1"),
            ]:
                with self.subTest(name=name, args=args):
                    self.check(header + "let mut n: i64 = 1; return " + name + "(" + args + ") }", code, message)

    def test_modes(self):
        for signature, call in [
            ("fn change(mut a: i64) {}\nfn test() { ", "change"),
            ("fn test(change: fn(mut i64) -> void) { ", "change"),
            ("trait Edit { fn change(self, mut a: i64) }\nfn test(t: dyn Edit) { ", "t.change"),
        ]:
            for arg in ("mut n", "n", "move n", "mut 1", "mut fixed"):
                with self.subTest(signature=signature, arg=arg):
                    self.check(signature + "let mut n: i64 = 0; let fixed: i64 = 2; " + call +
                               "(" + arg + ") }", None if arg == "mut n" else "E0203", "argument 1")
        self.check("fn own(move mut a: i64) {}\nfn test() { let mut n: i64 = 1; own(mut n) }",
                   "E0203", "argument 1")

    def test_generic_and_callbacks(self):
        for name in ("value", "renamed"):
            prefix = "fn id[T](" + name + ": T) -> T { return " + name + " }\n"
            self.check(prefix + "fn test() -> i64 { return id[i64](42) }")
            self.check(prefix + "fn test() -> i64 { return id[i64](false) }", "E0202", "argument 1")
        self.check("fn invoke(f: fn(fn() -> i64) -> i64, g: scoped fn() -> i64) -> i64 { return f(g) }",
                   "E0933")
        self.check("fn run(f: once fn() -> i64) -> i64 { return f() }\n"
                   "fn bad(g: once fn() -> i64) -> i64 { return run(g) + run(g) }", "E0941")

    def test_copy_and_transfer(self):
        self.check("struct Wide { a: i64, b: i64, c: i64 }\n"
                   "fn update(mut x: Wide, snapshot: Wide) { x.a = snapshot.b }\n"
                   "fn ok(mut x: Wide) { update(mut x, x) }")
        prefix = "@unique\nstruct Token { n: i64 }\nfn read(x: Token) -> i64 { return x.n }\n"
        for mode in ("move", "move mut"):
            api = prefix + "fn take(" + mode + " x: Token) -> i64 { return x.n }\n"
            self.check(api + "fn ok(move x: Token) -> i64 { return read(x) + read(x) + take(x) }")
            self.check(api + "fn bad(move x: Token) -> i64 { return take(x) + read(x) }", "E0208")
            self.check(api + "fn bad(x: Token) -> i64 { return take(x) }", "E0713")


if __name__ == "__main__":
    unittest.main()
