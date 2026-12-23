"""Regression tests for KOV-1797: or-pattern shared bindings and invalid String ordering comparisons."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class OrPatternAndStringCmpTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1797-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_or_pattern_shared_bindings_compile_and_run(self):
        source = self.kova.source("or_pattern_ok.kova", """
enum E { A(i64), B(i64), C(i64) }
enum Msg { Hello(String), Bye(String) }
enum Pair { Forward(i64, i64), Reverse(i64, i64) }
enum Inner { X(i64), Y(i64) }
enum Outer { Wrap(Inner), Direct(i64) }

fn extract_num(e: E) -> i64 {
    match e {
        E.A(m) | E.B(m) | E.C(m) => m,
    }
}

fn extract_text(m: Msg) -> String {
    match m {
        Msg.Hello(s) | Msg.Bye(s) => s,
    }
}

fn score(p: Pair) -> i64 {
    match p {
        Pair.Forward(x, y) | Pair.Reverse(y, x) => x * 10 + y,
    }
}

fn unwrap_nested(o: Outer) -> i64 {
    match o {
        Outer.Wrap(Inner.X(v) | Inner.Y(v)) | Outer.Direct(v) => v,
    }
}

fn guarded(e: E) -> i64 {
    match e {
        E.A(m) | E.B(m) if m > 10 => m,
        _ => 0,
    }
}

fn main() -> i64 {
    assert(extract_num(E.A(11)) == 11)
    assert(extract_num(E.B(22)) == 22)
    assert(extract_num(E.C(33)) == 33)
    assert(extract_text(Msg.Hello("hi")) == "hi")
    assert(extract_text(Msg.Bye("bye")) == "bye")
    assert(score(Pair.Forward(3, 4)) == 34)
    assert(score(Pair.Reverse(4, 3)) == 34)
    assert(unwrap_nested(Outer.Wrap(Inner.X(7))) == 7)
    assert(unwrap_nested(Outer.Wrap(Inner.Y(8))) == 8)
    assert(unwrap_nested(Outer.Direct(9)) == 9)
    assert(guarded(E.A(5)) == 0)
    assert(guarded(E.A(15)) == 15)
    assert(guarded(E.B(25)) == 25)
    return 0
}
""")
        self.kova.run("check", source)
        self.kova.run("run", source)

    def test_or_pattern_type_mismatch_rejected(self):
        source = self.kova.source("or_pattern_type_mismatch.kova", """
enum E { A(i64), B(String) }
fn bad(e: E) -> i64 {
    match e {
        E.A(m) | E.B(m) => 0,
    }
}
fn main() -> i64 { return bad(E.A(1)) }
""")
        diags = self.kova.diagnostics(source)
        self.assertTrue(
            any(d["code"] == "E0202" and "incompatible types" in d["message"] for d in diags),
            f"expected E0202 for mismatched or-pattern binding types, got: {diags}",
        )

    def test_or_pattern_missing_binding_rejected(self):
        cases = (
            ("missing_right.kova", "E.A(m) | E.B => m,"),
            ("missing_left.kova", "E.B | E.A(m) => m,"),
        )
        for filename, arm in cases:
            with self.subTest(filename=filename):
                source = self.kova.source(filename, f"""
enum E {{ A(i64), B }}
fn bad(e: E) -> i64 {{
    match e {{
        {arm}
    }}
}}
fn main() -> i64 {{ return bad(E.B) }}
""")
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0202" and "not bound in all or-pattern alternatives" in d["message"] for d in diags),
                    f"expected E0202 for missing or-pattern binding, got: {diags}",
                )

    def test_string_ordering_comparisons_rejected_in_frontend(self):
        for name, op in (("lt", "<"), ("le", "<="), ("gt", ">"), ("ge", ">=")):
            with self.subTest(op=op):
                source = self.kova.source(f"string_{name}.kova", f"""
fn main() -> i64 {{
    let a = "alpha"
    let b = "beta"
    if a {op} b {{ return 1 }}
    return 0
}}
""")
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0202" and "ordering comparison operator cannot be applied to type `String`" in d["message"] for d in diags),
                    f"expected E0202 for String {op} String, got: {diags}",
                )

    def test_numeric_and_char_ordering_and_string_equality_pass(self):
        source = self.kova.source("valid_cmp.kova", """
fn main() -> i64 {
    let a: i64 = 10
    let b: i64 = 20
    assert(b > a)
    assert(a < b)
    assert(a <= a)
    assert(b >= a)

    let x: f64 = 1.5
    let y: f64 = 2.5
    assert(y > x)
    assert(x < y)
    assert(x <= x)
    assert(y >= x)

    let c1: char = 'a'
    let c2: char = 'z'
    assert(c1 < c2)
    assert(c2 > c1)

    let s1 = "abc"
    let s2 = "def"
    assert(s1 != s2)
    assert(s1 == "abc")
    return 0
}
""")
        self.kova.run("check", source)
        self.kova.run("run", source)


if __name__ == "__main__":
    unittest.main()
