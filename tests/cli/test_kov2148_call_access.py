"""KOV-2148 positional reads, simultaneous loans and projection provenance."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class CallAccess(unittest.TestCase):
    def check(self, source, error=None):
        with tempfile.TemporaryDirectory(prefix="kov2148-") as tmp:
            main = Path(tmp) / "main.kova"
            main.write_text("package main\n" + source + "\n", encoding="utf8")
            result = subprocess.run(
                [str(KOVA), "check", "--format=json", str(main)], cwd=tmp,
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                         KOVA_NO_CACHE="1"), capture_output=True, text=True, timeout=90)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, int(error is not None), output)
            if error:
                errors = [d for target in json.loads(result.stdout)["targets"]
                          for d in target["diagnostics"] if d["severity"] == "error"]
                self.assertEqual([d["code"] for d in errors], [error], output)
                self.assertEqual(errors[0]["line"], len(source.splitlines()) + 1, output)

    def test_vec_rebase_is_specific_to_the_library_method(self):
        self.check("import std.collections.{Vec}\n"
                   "fn ok(mut v: Vec[i64]) { v.extend_from_slice(v.as_slice()[0..1]) }")
        self.check("struct Vec { data: []i64 }\n"
                   "impl Vec { fn extend_from_slice(mut self, src: []i64) {} }\n"
                   "fn bad(mut v: Vec) { v.extend_from_slice(v.data) }", "E0944")

    def test_capability_in_caller(self):
        for bound, error in ((": Copy", None), ("", "E0944")):
            with self.subTest(bound=bound):
                self.check("fn take[T](mut dst: T, src: T) {}\n"
                           f"fn forward[T{bound}](mut x: T) {{ take[T](mut x, x) }}", error)
        self.check("fn take(mut dst: String, src: String) {}\n"
                   "fn bad(mut x: String) { take(mut x, x) }", "E0944")
        self.check("fn take[T](move x: T) {}\n"
                   "fn bad[T](x: T) { take[T](x) }", "E0713")

    def test_projection_source_and_size(self):
        for fields in ("a: i64", "a: i64, b: i64, c: i64"):
            prefix = f"struct P {{ {fields} }}\n"
            with self.subTest(fields=fields):
                self.check(prefix + "struct Box { p: P }\n"
                           "fn take(src: P, mut dst: Box) {}\n"
                           "fn ok(mut b: Box) { take(b.p, mut b) }")
                view = prefix + "fn take(src: P, dst: []mut P) {}\n"
                self.check(view + "fn bad(s: []mut P) { take(s[0], s) }", "E0944")
                self.check(view + "fn ok(s: []mut P) { take(s[0], s[1..2]) }")

    def test_reservation_order(self):
        prefix = ("fn change(mut x: i64) -> i64 { x = 99; return x }\n"
                  "fn outer(mut dst: i64, n: i64) {}\n"
                  "fn reverse(n: i64, mut dst: i64) {}\n")
        self.check(prefix + "fn bad(mut x: i64) { outer(mut x, change(mut x)) }", "E0944")
        self.check(prefix + "fn ok(mut x: i64) { outer(mut x, x); reverse(x, mut x) }")
        self.check(prefix + "fn ok(mut x: i64) { reverse(change(mut x), mut x) }")
        self.check("fn consume(move x: String) -> i64 { return 0 }\n"
                   "fn outer(mut dst: String, n: i64) {}\n"
                   "fn bad(move mut x: String) { outer(mut x, consume(move x)) }", "E0944")
        self.check("import std.collections.{Vec}\n"
                   "fn outer(mut dst: Vec[i64], n: i64) {}\n"
                   "fn bad(mut v: Vec[i64]) { outer(mut v, { v.push(1); v.len() }) }", "E0944")

    def test_copy_snapshot(self):
        for fields in ("a: i64", "a: i64, b: i64, c: i64"):
            prefix = (f"struct P {{ {fields} }}\n"
                      "fn change(mut x: P) -> i64 { x.a = 9; return 0 }\n"
                      "fn observe(before: P, n: i64) -> i64 { return before.a }\n")
            with self.subTest(fields=fields):
                self.check(prefix + "fn probe(mut x: P) -> i64 { return observe(x, change(mut x)) }")
                self.check(prefix + "fn ok(x: P, mut y: P) -> i64 { return observe(x, change(mut y)) }")

    def test_generic_transfer_reuse(self):
        for bound, error in (("", "E0208"), (": Copy", None)):
            self.check("fn take[T](move x: T) {}\n"
                       f"fn twice[T{bound}](move x: T) {{ take[T](x); take[T](x) }}", error)

    def test_computed_view_owners(self):
        for base in ("if cond { s.as_slice() } else { t.as_slice() }",
                     "match cond { true => s.as_slice(), false => t.as_slice() }"):
            for owner in ("s", "t"):
                with self.subTest(base=base, owner=owner):
                    self.check("fn take(n: i64, dst: []mut i64) {}\n"
                               "fn bad(cond: bool, s: []mut i64, t: []mut i64) "
                               f"{{ take(({base})[0], {owner}) }}", "E0944")

    def test_disjoint_view_conversions(self):
        prefix = "fn mix(src: []i64, dst: []mut i64) {}\n"
        self.check(prefix + "struct Two { a: []mut i64, b: []mut i64 }\n"
                   "fn ok(t: Two) { mix(t.a.as_slice(), t.b) }")
        self.check(prefix + "fn ok(s: []mut i64) { mix(s[0..2].as_slice(), s[2..4]) }")

    def test_view_and_capture_outlive_evaluation(self):
        self.check("struct View { xs: []i64 }\n"
                   "fn take(mut dst: View, src: View) {}\n"
                   "fn bad(mut x: View) { take(mut x, x) }", "E0944")
        self.check("fn apply(mut dst: i64, cb: fn() -> i64) {}\n"
                   "fn bad(mut x: i64) { apply(mut x, || -> i64 { return x }) }", "E0944")

    def test_copy_parameter_projection_cannot_escape(self):
        for length in (2, 3):
            with self.subTest(length=length):
                self.check(f"fn bad(a: [{length}]i64) -> []i64 {{ return a[..] }}", "E0712")


if __name__ == "__main__":
    unittest.main()
