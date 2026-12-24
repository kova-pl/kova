"""Regression tests for w2-kova-hir-check-borrow-mono (FINDING-2..FINDING-6)."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def compiler_bin() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class W2HirCheckBorrowMonoTests(unittest.TestCase):
    def run_check(self, source: str, name: str = "case.kova"):
        with tempfile.TemporaryDirectory(prefix="w2-hir-test-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            env = dict(os.environ)
            env["KEEL_NO_CACHE"] = "1"
            return subprocess.run(
                [str(compiler_bin()), "check", str(src)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )

    # ── FINDING-2: @derive(Clone) / @derive(Copy) must reject @unique ──

    def test_f2_derive_clone_direct_unique_rejected(self):
        res = self.run_check(
            """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
@unique
struct UniqueToken { id: i64 }

fn main() -> void {}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0827", res.stdout + res.stderr)

    def test_f2_derive_clone_transitive_unique_struct_and_enum_rejected(self):
        res_struct = self.run_check(
            """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct Cap { id: i64 }

@derive(Clone)
struct Holder { cap: Cap }

fn main() -> void {}
"""
        )
        self.assertNotEqual(res_struct.returncode, 0, res_struct.stdout + res_struct.stderr)
        self.assertIn("E0827", res_struct.stdout + res_struct.stderr)

        res_enum = self.run_check(
            """\
package main
import std.derive.{Clone, derive_clone}

@unique
struct Cap { id: i64 }

@derive(Clone)
enum Wrap {
    Empty,
    Full(Cap),
}

fn main() -> void {}
"""
        )
        self.assertNotEqual(res_enum.returncode, 0, res_enum.stdout + res_enum.stderr)
        self.assertIn("E0827", res_enum.stdout + res_enum.stderr)

    def test_f2_derive_copy_unique_rejected(self):
        res = self.run_check(
            """\
package main

@derive(Copy)
@unique
struct UniqueCopy { token: i64 }

fn main() -> void {}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0827", res.stdout + res.stderr)

    def test_f2_derive_clone_non_unique_passes(self):
        res = self.run_check(
            """\
package main
import std.derive.{Clone, derive_clone}

@derive(Clone)
struct Plain { x: i64, y: i64 }

fn main() -> i64 {
    let p = Plain { x: 1, y: 2 }
    let p2 = p.clone()
    return p.x + p2.y
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── FINDING-3: struct/enum wrapping []mut T aliasing check ──

    def test_f3_struct_wrapped_mut_slice_sibling_alias_rejected(self):
        res = self.run_check(
            """\
struct Holder { s: []mut i64 }

fn touch(a: Holder, b: []i64) -> i64 {
    a.s[0] = 99
    return b[0]
}

fn main() -> i64 {
    let mut arr = [1, 2, 3]
    let h = Holder { s: arr.as_mut_slice() }
    let r = arr.as_slice()
    return touch(h, r)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0712", res.stdout + res.stderr)

    def test_f3_enum_wrapped_mut_slice_sibling_alias_rejected(self):
        res = self.run_check(
            """\
enum SliceBox {
    Empty,
    Mut([]mut i64),
}

fn touch(a: SliceBox, b: []i64) -> i64 {
    return b[0]
}

fn main() -> i64 {
    let mut arr = [1, 2, 3]
    let h = SliceBox.Mut(arr.as_mut_slice())
    let r = arr.as_slice()
    return touch(h, r)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0712", res.stdout + res.stderr)

    def test_f3_struct_wrapped_mut_slice_interleaved_use_rejected(self):
        res = self.run_check(
            """\
struct Holder { s: []mut i64 }

fn main() -> i64 {
    let mut arr = [1, 2, 3]
    let h = Holder { s: arr.as_mut_slice() }
    let r = arr.as_slice()
    h.s[0] = 42
    return r[0]
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_f3_disjoint_split_at_mut_passes(self):
        res = self.run_check(
            """\
import std.core.{split_at_mut}

struct PairArr {
    a: [2]i64,
    b: [2]i64,
}

fn touch_two(x: []mut i64, y: []i64) -> i64 {
    x[0] = 7
    return x[0] + y[0]
}

fn main() -> i64 {
    let mut arr = [1, 2, 3, 4]
    let s = arr.as_mut_slice()
    let (mut left, mut right) = split_at_mut(s, 2)
    left[0] = 10
    right[0] = 20
    let mut p = PairArr { a: [1, 2], b: [3, 4] }
    return left[0] + right[0] + touch_two(p.a.as_mut_slice(), p.b.as_slice())
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── FINDING-4: zero-method marker trait conditional impl bounds ──

    def test_f4_marker_trait_conditional_impl_unsatisfied_rejected(self):
        res = self.run_check(
            """\
trait Copyable {}
trait Marker {}
struct Box[T] { val: T }
impl[T: Copyable] Marker for Box[T] {}
struct NotCopy { x: i64 }

fn need_marker[M: Marker](m: M) -> i64 { return 1 }

fn main() -> i64 {
    let b = Box[NotCopy] { val: NotCopy { x: 1 } }
    return need_marker(b)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0210", res.stdout + res.stderr)

    def test_f4_marker_trait_generic_caller_missing_bound_rejected(self):
        res = self.run_check(
            """\
trait Copyable {}
trait Marker {}
struct Box[T] { val: T }
impl[T: Copyable] Marker for Box[T] {}

fn need_marker[M: Marker](m: M) -> i64 { return 1 }
fn forward[T](b: Box[T]) -> i64 { return need_marker(b) }

fn main() -> i64 { return 0 }
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertTrue("E0210" in combined or "E0913" in combined, combined)

    def test_f4_marker_trait_multi_param_missing_one_bound_rejected(self):
        res = self.run_check(
            """\
trait T1 {}
trait T2 {}
trait Marker {}
struct Pair[A, B] { a: A, b: B }
impl[A: T1, B: T2] Marker for Pair[A, B] {}
struct HasT1 { v: i64 }
impl T1 for HasT1 {}
struct NoT2 { v: i64 }

fn need_marker[M: Marker](m: M) -> i64 { return 1 }

fn main() -> i64 {
    let p = Pair[HasT1, NoT2] { a: HasT1 { v: 1 }, b: NoT2 { v: 2 } }
    return need_marker(p)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0210", res.stdout + res.stderr)

    def test_f4_marker_trait_conditional_and_transitive_passes(self):
        res = self.run_check(
            """\
trait Copyable {}
trait Marker {}
struct Box[T] { val: T }
impl[T: Copyable] Copyable for Box[T] {}
impl[T: Copyable] Marker for Box[T] {}
struct IsCopy { x: i64 }
impl Copyable for IsCopy {}

fn need_marker[M: Marker](m: M) -> i64 { return 1 }

fn main() -> i64 {
    let b1 = Box[IsCopy] { val: IsCopy { x: 1 } }
    let b2 = Box[Box[IsCopy]] { val: b1 }
    return need_marker(b2)
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # ── FINDING-5: control-flow, orelse/catch, ?, and closure return type checks ──

    def test_f5_if_else_branch_mismatch_rejected(self):
        res = self.run_check(
            """\
fn pick(c: bool) -> i64 {
    let x = if c { 1 } else { "oops" }
    return x
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0202", res.stdout + res.stderr)

    def test_f5_match_arm_mismatch_rejected(self):
        res = self.run_check(
            """\
fn pick(n: i64) -> i64 {
    let x = match n {
        0 => 1,
        _ => "oops",
    }
    return x
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0202", res.stdout + res.stderr)

    def test_f5_orelse_and_catch_mismatch_rejected(self):
        res_orelse = self.run_check(
            """\
fn f(o: Option[i64]) -> i64 {
    return o orelse "bad"
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res_orelse.returncode, 0, res_orelse.stdout + res_orelse.stderr)
        self.assertIn("E0202", res_orelse.stdout + res_orelse.stderr)

        res_catch = self.run_check(
            """\
fn f(r: Result[i64, String]) -> i64 {
    return r catch _e { "bad" }
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res_catch.returncode, 0, res_catch.stdout + res_catch.stderr)
        self.assertIn("E0202", res_catch.stdout + res_catch.stderr)

    def test_f5_try_operator_invalid_operand_and_return_type_rejected(self):
        res_non_res = self.run_check(
            """\
fn f(x: i64) -> Result[i64, String] {
    let y = x?
    return Ok(y)
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res_non_res.returncode, 0, res_non_res.stdout + res_non_res.stderr)
        self.assertIn("E0202", res_non_res.stdout + res_non_res.stderr)

        res_wrong_ret = self.run_check(
            """\
fn f(r: Result[i64, String]) -> i64 {
    let y = r?
    return y
}
fn main() -> void {}
"""
        )
        self.assertNotEqual(res_wrong_ret.returncode, 0, res_wrong_ret.stdout + res_wrong_ret.stderr)
        self.assertIn("E0202", res_wrong_ret.stdout + res_wrong_ret.stderr)

    def test_f5_closure_explicit_return_mismatch_rejected(self):
        res = self.run_check(
            """\
fn main() -> void {
    let f = |x: i64| -> i64 { "not_an_int" }
    let _ = f(1)
}
"""
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0202", res.stdout + res.stderr)

    def test_f5_diverging_and_valid_control_flow_passes(self):
        res = self.run_check(
            """\
fn test_if_diverge(c: bool) -> i64 {
    let x = if c { 1 } else { return 0 }
    return x
}

fn test_orelse_return(o: Option[i64]) -> i64 {
    let v = o orelse { return 0 }
    return v
}

fn test_catch_return(r: Result[i64, String]) -> Result[i64, String] {
    let v = r catch e { return Err(e) }
    return Ok(v + 1)
}

fn test_match_diverge(o: Option[i64]) -> i64 {
    let v = match o {
        Some(n) => n,
        None => { return -1 },
    }
    return v
}

fn test_stmt_if_match(c: bool, o: Option[i64]) -> void {
    if c {
        let _ = 1
    } else {
        let _ = "ok"
    }
    match o {
        Some(n) => { let _ = n },
        None => { let _ = "none" },
    }
}

fn test_generic_try[T](o: Option[T]) -> Option[T] {
    let v = o?
    return Some(v)
}

fn main() -> i64 {
    let g = |x: i64| x + 1
    return test_if_diverge(true) + test_orelse_return(Some(2)) + test_match_diverge(Some(3)) + g(4)
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
