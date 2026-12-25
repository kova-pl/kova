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
            env["KOVA_NO_CACHE"] = "1"
            return subprocess.run(
                [str(compiler_bin()), "check", str(src)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )

    def run_check_files(self, files: dict[str, str], entry: str = "main.kova"):
        with tempfile.TemporaryDirectory(prefix="w2-hir-multi-") as tmp:
            root = Path(tmp)
            for rel, content in files.items():
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8")
            env = dict(os.environ)
            env["KOVA_NO_CACHE"] = "1"
            return subprocess.run(
                [str(compiler_bin()), "check", str(root / entry)],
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


    # ── Stage 4 R1 review regression tests (ISSUE-1..ISSUE-5) ──

    def test_issue1_unannotated_closure_does_not_inherit_outer_ret_type(self):
        res = self.run_check(
            """\
fn main() -> i64 {
    let f = |o: Option[i64]| {
        let v = o?
        return Some(v + 1)
    }
    match f(Some(41)) {
        Some(n) => return n,
        None => return 0,
    }
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_issue1_explicit_void_closure_non_void_tail_rejected(self):
        res_bad = self.run_check(
            """\
fn main() -> void {
    let f = |x: i64| -> void { x + 1 }
    f(1)
}
"""
        )
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertIn("E0202", res_bad.stdout + res_bad.stderr)

        res_ok = self.run_check(
            """\
fn main() -> void {
    let f = |x: i64| -> void { let _ = x + 1 }
    f(1)
}
"""
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

    def test_issue2_value_position_if_else_and_match_void_mix_rejected(self):
        cases = [
            """\
fn noop() -> void {}
fn f(c: bool) -> i64 {
    let x = if c { 1 } else { noop() }
    return x
}
fn main() -> void {}
""",
            """\
fn noop() -> void {}
fn main() -> void {
    let x = if true { noop() } else { 1 }
    let _ = x
}
""",
            """\
fn noop() -> void {}
fn f(n: i64) -> i64 {
    let x = match n {
        0 => 1,
        _ => noop(),
    }
    return x
}
fn main() -> void {}
""",
            """\
fn noop() -> void {}
fn main() -> void {
    let n: i64 = 0
    let x = match n {
        0 => noop(),
        _ => 1,
    }
    let _ = x
}
""",
        ]
        for idx, src in enumerate(cases):
            with self.subTest(case=idx):
                res = self.run_check(src)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("E0202", res.stdout + res.stderr)

    def test_issue3_untyped_int_literal_coerces_res_ty_in_if_and_match(self):
        res = self.run_check(
            """\
fn takes_u32(v: u32) -> u32 { return v }

fn test_if(c: bool, y: u32) -> u32 {
    let x = if c { 0 } else { y }
    return takes_u32(x)
}

fn test_match(n: i64, y: u32) -> u32 {
    let x = match n {
        0 => 0,
        _ => y,
    }
    return takes_u32(x)
}

fn main() -> void {
    let y: u32 = 7
    let _ = test_if(true, y)
    let _ = test_match(1, y)
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_issue4_cross_module_conditional_marker_bound_enforced(self):
        lib_src = """\
package lib

pub trait Req {}
pub trait Marker {}
pub struct Boxed[T] { pub v: T }
impl[T: Req] Marker for Boxed[T] {}
pub fn require_marker[T: Marker](x: T) -> void {}
"""
        res_bad = self.run_check_files(
            {
                "lib.kova": lib_src,
                "main.kova": """\
package main
import lib.{Boxed, require_marker}

struct Bad { x: i64 }

fn main() -> void {
    require_marker(Boxed { v: Bad { x: 1 } })
}
""",
            }
        )
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertIn("E0210", res_bad.stdout + res_bad.stderr)

        res_ok = self.run_check_files(
            {
                "lib.kova": lib_src,
                "main.kova": """\
package main
import lib.{Boxed, Req, require_marker}

struct Good { x: i64 }
impl Req for Good {}

fn main() -> void {
    require_marker(Boxed { v: Good { x: 1 } })
}
""",
            }
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

    def test_issue4_builtin_generic_and_blanket_marker_impl(self):
        res_opt_ok = self.run_check(
            """\
trait Copyable {}
trait MyMarker {}
struct YesCopy { x: i64 }
impl Copyable for YesCopy {}
impl[T: Copyable] MyMarker for Option[T] {}
fn need[T: MyMarker](x: T) -> void {}

fn main() -> void {
    let o: Option[YesCopy] = Some(YesCopy { x: 1 })
    need(o)
}
"""
        )
        self.assertEqual(res_opt_ok.returncode, 0, res_opt_ok.stdout + res_opt_ok.stderr)

        res_opt_bad = self.run_check(
            """\
trait Copyable {}
trait MyMarker {}
struct NoCopy { x: i64 }
impl[T: Copyable] MyMarker for Option[T] {}
fn need[T: MyMarker](x: T) -> void {}

fn main() -> void {
    let o: Option[NoCopy] = Some(NoCopy { x: 1 })
    need(o)
}
"""
        )
        self.assertNotEqual(res_opt_bad.returncode, 0, res_opt_bad.stdout + res_opt_bad.stderr)
        self.assertIn("E0210", res_opt_bad.stdout + res_opt_bad.stderr)

        res_blanket_ok = self.run_check(
            """\
trait Copyable {}
trait MyMarker {}
struct YesCopy { x: i64 }
impl Copyable for YesCopy {}
impl[T: Copyable] MyMarker for T {}
fn need[T: MyMarker](x: T) -> void {}

fn main() -> void {
    need(YesCopy { x: 1 })
}
"""
        )
        self.assertEqual(res_blanket_ok.returncode, 0, res_blanket_ok.stdout + res_blanket_ok.stderr)

        res_blanket_bad = self.run_check(
            """\
trait Copyable {}
trait MyMarker {}
struct NoCopy { x: i64 }
impl[T: Copyable] MyMarker for T {}
fn need[T: MyMarker](x: T) -> void {}

fn main() -> void {
    need(NoCopy { x: 1 })
}
"""
        )
        self.assertNotEqual(res_blanket_bad.returncode, 0, res_blanket_bad.stdout + res_blanket_bad.stderr)
        self.assertIn("E0210", res_blanket_bad.stdout + res_blanket_bad.stderr)

    def test_issue5_wrapped_mut_slice_loan_via_mut_arg_and_inherent_mut_self(self):
        res_mut_arg = self.run_check(
            """\
struct Holder { s: []mut i64 }

fn wrap(mut a: [3]i64) -> Holder {
    return Holder { s: a.as_mut_slice() }
}

fn touch(mut h1: Holder, mut h2: Holder) -> void {
    h1.s[0] = 1
    h2.s[0] = 2
}

fn main() -> void {
    let mut arr: [3]i64 = [1, 2, 3]
    let mut h1 = wrap(mut arr)
    let mut h2 = wrap(mut arr)
    touch(mut h1, mut h2)
}
"""
        )
        self.assertNotEqual(res_mut_arg.returncode, 0, res_mut_arg.stdout + res_mut_arg.stderr)
        self.assertIn("E0712", res_mut_arg.stdout + res_mut_arg.stderr)

        res_mut_self = self.run_check(
            """\
struct Holder { s: []mut i64 }
struct Buf { data: [3]i64 }

impl Buf {
    fn view(mut self) -> Holder {
        return Holder { s: self.data.as_mut_slice() }
    }
}

fn touch(mut h1: Holder, mut h2: Holder) -> void {
    h1.s[0] = 1
    h2.s[0] = 2
}

fn main() -> void {
    let mut buf = Buf { data: [1, 2, 3] }
    let mut h1 = buf.view()
    let mut h2 = buf.view()
    touch(mut h1, mut h2)
}
"""
        )
        self.assertNotEqual(res_mut_self.returncode, 0, res_mut_self.stdout + res_mut_self.stderr)
        self.assertIn("E0712", res_mut_self.stdout + res_mut_self.stderr)


    def test_r2_issue1_static_and_option_self_trait_impl_bounds(self):
        # Static-method conditional impl: impl[T: Copyable] Tag for Box[T]
        res_static_bad = self.run_check(
            """\
trait Copyable {}
trait Tag {
    fn tag() -> i64
}
struct Box[T] { val: T }
struct NotCopy { x: i64 }

impl[T: Copyable] Tag for Box[T] {
    fn tag() -> i64 { return 1 }
}

fn need_tag[T: Tag](v: T) -> i64 { return 0 }

fn main() -> void {
    let b = Box[NotCopy] { val: NotCopy { x: 1 } }
    let _ = need_tag(b)
}
"""
        )
        self.assertNotEqual(res_static_bad.returncode, 0, res_static_bad.stdout + res_static_bad.stderr)
        self.assertIn("E0210", res_static_bad.stdout + res_static_bad.stderr)

        res_static_ok = self.run_check(
            """\
trait Copyable {}
trait Tag {
    fn tag() -> i64
}
struct Box[T] { val: T }
struct YesCopy { x: i64 }
impl Copyable for YesCopy {}

impl[T: Copyable] Tag for Box[T] {
    fn tag() -> i64 { return 1 }
}

fn need_tag[T: Tag](v: T) -> i64 { return 0 }

fn main() -> void {
    let b = Box[YesCopy] { val: YesCopy { x: 1 } }
    let _ = need_tag(b)
}
"""
        )
        self.assertEqual(res_static_ok.returncode, 0, res_static_ok.stdout + res_static_ok.stderr)

        # Blanket static-method impl: impl[T: Copyable] Tag for T
        res_blanket_bad = self.run_check(
            """\
trait Copyable {}
trait Tag {
    fn tag() -> i64
}
struct NotCopy { x: i64 }

impl[T: Copyable] Tag for T {
    fn tag() -> i64 { return 1 }
}

fn need_tag[T: Tag](v: T) -> i64 { return 0 }

fn main() -> void {
    let _ = need_tag(NotCopy { x: 1 })
}
"""
        )
        self.assertNotEqual(res_blanket_bad.returncode, 0, res_blanket_bad.stdout + res_blanket_bad.stderr)
        self.assertIn("E0210", res_blanket_bad.stdout + res_blanket_bad.stderr)

        # Wrapper return type impl: trait TryMake { fn try_make() -> Option[Self] }
        res_opt_self_bad = self.run_check(
            """\
trait Copyable {}
trait TryMake {
    fn try_make() -> Option[Self]
}
struct Box[T] { val: T }
struct NotCopy { x: i64 }

impl[T: Copyable] TryMake for Box[T] {
    fn try_make() -> Option[Box[T]] { return None }
}

fn need_make[T: TryMake](v: T) -> i64 { return 0 }

fn main() -> void {
    let b = Box[NotCopy] { val: NotCopy { x: 1 } }
    let _ = need_make(b)
}
"""
        )
        self.assertNotEqual(res_opt_self_bad.returncode, 0, res_opt_self_bad.stdout + res_opt_self_bad.stderr)
        self.assertIn("E0210", res_opt_self_bad.stdout + res_opt_self_bad.stderr)

    def test_r2_issue2_unannotated_closure_return_consistency(self):
        # Explicit return vs non-diverging tail mismatch
        res_ret_tail = self.run_check(
            """\
fn main() -> void {
    let f = |c: bool| {
        if c {
            return 1
        }
        "oops"
    }
    let _ = f(true)
}
"""
        )
        self.assertNotEqual(res_ret_tail.returncode, 0, res_ret_tail.stdout + res_ret_tail.stderr)
        self.assertIn("E0202", res_ret_tail.stdout + res_ret_tail.stderr)

        # Two conflicting explicit returns
        res_two_rets = self.run_check(
            """\
fn main() -> void {
    let f = |c: bool| {
        if c {
            return 1
        }
        return "oops"
    }
    let _ = f(true)
}
"""
        )
        self.assertNotEqual(res_two_rets.returncode, 0, res_two_rets.stdout + res_two_rets.stderr)
        self.assertIn("E0202", res_two_rets.stdout + res_two_rets.stderr)

        # Matching returns & tail expression succeed
        res_ok = self.run_check(
            """\
fn main() -> void {
    let f1 = |c: bool| {
        if c {
            return 1
        }
        2
    }
    let f2 = |c: bool, x: u32| {
        if c {
            return x
        }
        return 1
    }
    let _ = f1(true)
    let _ = f2(true, 3)
}
"""
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

    def test_r3_imported_witness_trait_rejected_conditional_impl_not_bypassed(self):
        for trait_name in ("BitwiseCopy", "AnyBitPattern", "NoPadding"):
            with self.subTest(trait=trait_name):
                lib_src = f"""\
package lib

pub trait Req {{}}
pub trait {trait_name} {{}}
pub struct Boxed[T] {{ pub v: T }}
impl[T: Req] {trait_name} for Boxed[T] {{}}
pub fn require_witness[T: {trait_name}](x: T) -> void {{}}
"""
                res_bad = self.run_check_files(
                    {
                        "lib.kova": lib_src,
                        "main.kova": """\
package main
import lib.{Boxed, require_witness}

struct Bad { x: i64 }

fn main() -> void {
    require_witness(Boxed { v: Bad { x: 1 } })
}
""",
                    }
                )
                self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
                self.assertIn("E0210", res_bad.stdout + res_bad.stderr)

                res_ok = self.run_check_files(
                    {
                        "lib.kova": lib_src,
                        "main.kova": """\
package main
import lib.{Boxed, Req, require_witness}

struct Good { x: i64 }
impl Req for Good {}

fn main() -> void {
    require_witness(Boxed { v: Good { x: 1 } })
}
""",
                    }
                )
                self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

    def test_r3_cross_file_default_method_conditional_impl_enforces_bounds(self):
        trait_file = """\
package main

trait Req {}
trait HasDefault {
    fn tag(self) -> i64 { return 1 }
}
"""
        res_bad = self.run_check_files(
            {
                "mod.kova": "module demo\n",
                "traits.kova": trait_file,
                "main.kova": """\
package main

struct Boxed[T] { v: T }
impl[T: Req] HasDefault for Boxed[T] {}
struct Bad { x: i64 }

fn need_default[T: HasDefault](x: T) -> i64 { return x.tag() }

fn main() -> void {
    let _ = need_default(Boxed { v: Bad { x: 1 } })
}
""",
            }
        )
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertIn("E0210", res_bad.stdout + res_bad.stderr)

        res_ok = self.run_check_files(
            {
                "mod.kova": "module demo\n",
                "traits.kova": trait_file,
                "main.kova": """\
package main

struct Boxed[T] { v: T }
impl[T: Req] HasDefault for Boxed[T] {}
struct Good { x: i64 }
impl Req for Good {}

fn need_default[T: HasDefault](x: T) -> i64 { return x.tag() }

fn main() -> void {
    let _ = need_default(Boxed { v: Good { x: 1 } })
}
""",
            }
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

    def test_while_true_diverges_only_without_break(self):
        res_ok = self.run_check(
            """\
package main

fn pick(o: Option[i64]) -> i64 {
    let mut n: i64 = 0
    return match o {
        Some(v) => v,
        None => {
            while true {
                n += 1
            }
        }
    }
}

fn main() -> void {
    let _ = pick(Some(1))
}
"""
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

        bad_cases = {
            "catch_break": """\
package main

fn fail() -> Result[i64, String] { return Err("e") }

fn pick(o: Option[i64]) -> i64 {
    return match o {
        Some(v) => v,
        None => {
            while true {
                let _ = fail() catch _e { break }
            }
        }
    }
}

fn main() -> void { let _ = pick(Some(1)) }
""",
            "orelse_break": """\
package main

fn pick(o: Option[i64], inner: Option[i64]) -> i64 {
    return match o {
        Some(v) => v,
        None => {
            while true {
                let _ = inner orelse { break }
            }
        }
    }
}

fn main() -> void { let _ = pick(Some(1), None) }
""",
            "let_else_break": """\
package main

fn pick(o: Option[i64], inner: Option[i64]) -> i64 {
    return match o {
        Some(v) => v,
        None => {
            while true {
                let Some(_) = inner else { break }
            }
        }
    }
}

fn main() -> void { let _ = pick(Some(1), None) }
""",
            "assign_rhs_break": """\
package main

fn pick(o: Option[i64], c: bool) -> i64 {
    let mut x: i64 = 0
    return match o {
        Some(v) => v,
        None => {
            while true {
                x = if c { break } else { 1 }
            }
        }
    }
}

fn main() -> void { let _ = pick(Some(1), true) }
""",
        }
        for label, src in bad_cases.items():
            with self.subTest(label=label):
                res = self.run_check(src)
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("E0202", res.stdout + res.stderr)

    def test_borrow_loan_uses_borrowable_arg_not_arg0(self):
        res_ok = self.run_check(
            """\
package main

struct Spec { items: []i64, tag: i64, extra: i64 }
struct Table { data: []mut i64, len: i64 }

fn merge_table(spec: Spec, mut tbl: Table) -> Table {
    let _ = spec.tag
    return tbl
}

fn read_both(spec: Spec, tbl: Table) -> i64 {
    return spec.tag + tbl.len
}

fn run(spec: Spec, mut tbl: Table) -> i64 {
    tbl = merge_table(spec, tbl)
    return read_both(spec, tbl)
}

fn main() -> void {
    let mut arr: [2]i64 = [1, 2]
    let _ = run(Spec { items: [], tag: 1, extra: 2 }, Table { data: arr.as_mut_slice(), len: 2 })
}
"""
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

        res_bad = self.run_check(
            """\
package main

struct Table { data: []mut i64, len: i64 }

fn reborrow_arg1(tag: i64, mut src: []mut i64) -> Table {
    let _ = tag
    return Table { data: src, len: src.len() }
}

fn alias_both(a: []mut i64, b: Table) -> i64 {
    return a.len() + b.len
}

fn main() -> void {
    let mut arr: [2]i64 = [1, 2]
    let mut s = arr.as_mut_slice()
    let t = reborrow_arg1(7, mut s)
    let _ = alias_both(s, t)
}
"""
        )
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertTrue(
            "E0712" in (res_bad.stdout + res_bad.stderr)
            or "E0944" in (res_bad.stdout + res_bad.stderr),
            res_bad.stdout + res_bad.stderr,
        )

    def test_comptime_if_tail_value_in_match_arm(self):
        res = self.run_check(
            """\
package main

struct Config {
    flag: bool,
}

fn decode_flag[T](opt: Option[bool]) -> bool {
    let mut res_flag: bool = false
    comptime for (_idx, f) in meta.fields(comptime T) {
        comptime if f.is_bool {
            let v: bool = match opt {
                Some(b) => b,
                None => {
                    comptime if f.has_default {
                        f.default_value
                    } else {
                        false
                    }
                },
            }
            res_flag = v
        }
    }
    return res_flag
}

fn side_i64() -> i64 { return 1 }
fn side_void() -> void {}

fn void_stmt_comptime_if[T](opt: Option[i64]) -> void {
    comptime for (_idx, f) in meta.fields(comptime T) {
        comptime if f.is_bool {
            match opt {
                Some(_) => side_i64(),
                None => side_void(),
            }
        }
    }
}

fn main() -> void {
    let _ = decode_flag[Config](None)
    void_stmt_comptime_if[Config](Some(1))
}
"""
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


    def run_program(self, source: str, name: str = "case.kova"):
        with tempfile.TemporaryDirectory(prefix="w19-hir-run-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            out_bin = Path(tmp) / ("case_bin.exe" if os.name == "nt" else "case_bin")
            env = dict(os.environ)
            env["KOVA_NO_CACHE"] = "1"
            build = subprocess.run(
                [str(compiler_bin()), "build", str(src), "-o", str(out_bin)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            return subprocess.run(
                [str(out_bin)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )

    def run_program_sanitize_mem(self, source: str, name: str = "case.kova"):
        with tempfile.TemporaryDirectory(prefix="w19-hir-san-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            env = dict(os.environ)
            env["KOVA_NO_CACHE"] = "1"
            return subprocess.run(
                [str(compiler_bin()), "run", "--sanitize=mem", str(src)],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )

    # ── w19 FINDING-2: closure borrowed @unique parameter enforcement ──

    def test_w19_f2_closure_borrowed_unique_param_rejected_e0713(self):
        cases = (
            ("closure_consume_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let f = |x: DropCounter| -> i64 { return consume(x) }
    let d = DropCounter { id: 1 }
    return f(d)
}
fn main() -> i64 { return bad() }
"""),
            ("closure_return_param", """
@unique
struct DropCounter { id: i64 }
fn bad() -> i64 {
    let f = |x: DropCounter| -> DropCounter { return x }
    let d = DropCounter { id: 2 }
    let out = f(d)
    return out.id
}
fn main() -> i64 { return bad() }
"""),
            ("closure_consume_param_field", """
@unique
struct DropCounter { id: i64 }
@unique
struct Wrapper { inner: DropCounter }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let f = |x: Wrapper| -> i64 { return consume(x.inner) }
    let w = Wrapper { inner: DropCounter { id: 3 } }
    return f(w)
}
fn main() -> i64 { return bad() }
"""),
        )
        for name, src in cases:
            with self.subTest(case=name):
                res = self.run_check(src, f"{name}.kova")
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("E0713", res.stdout + res.stderr)

    def test_w19_f2_closure_borrowing_unique_param_drops_once(self):
        run = self.run_program("""
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn main() -> i64 {
    let mut drops = out_i64()
    let dptr = drops.as_mut_ptr()
    let mut got: i64 = 0
    {
        let f = |x: DropCounter| -> i64 { return x.id }
        let d = DropCounter { id: 17, drops: dptr }
        got = f(d)
    }
    assert_eq(got, 17)
    assert_eq(unsafe { *dptr }, 1)
    println("closure-borrow-ok")
    return 0
}
""", "closure_borrow_ok.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), "closure-borrow-ok")

    # ── w19 FINDING-3: && / || short-circuit ownership join & divergence isolation ──

    def test_w19_f3_logical_rhs_diverge_does_not_skip_subsequent_checks(self):
        res = self.run_check("""
@unique
struct U { id: i64 }
fn consume(move u: U) -> i64 { return u.id }
fn bad(cond: bool) -> bool {
    let u = U { id: 1 }
    let _ = cond && { return true; false }
    let _ = consume(move u)
    let _ = consume(move u)
    return false
}
fn main() -> i64 { return 0 }
""", "short_circuit_diverge_e0208.kova")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0208", res.stdout + res.stderr)

    def test_w19_f3_logical_or_conditional_move_sets_maybe_moved(self):
        res = self.run_check("""
@unique
struct U { id: i64 }
fn consume(move u: U) -> i64 { return u.id }
fn use_u(u: U) -> i64 { return u.id }
fn bad(cond: bool) -> i64 {
    let u = U { id: 1 }
    let _ = cond || { let _ = consume(move u); true }
    return use_u(u)
}
fn main() -> i64 { return 0 }
""", "short_circuit_or_maybe_moved.kova")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("E0208", res.stdout + res.stderr)

    def test_w19_f3_logical_rhs_diverge_move_does_not_poison_fallthrough(self):
        run = self.run_program("""
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn consume(move c: DropCounter) -> i64 { return c.id }

fn run_case(cond: bool, drops: *mut i64) -> bool {
    let u = DropCounter { id: 5, drops: drops }
    let _ = cond && {
        let _ = consume(move u)
        return true
        false
    }
    let _ = consume(move u)
    return false
}

fn main() -> i64 {
    let mut d1 = out_i64()
    let p1 = d1.as_mut_ptr()
    assert_eq(run_case(false, p1), false)
    assert_eq(unsafe { *p1 }, 1)
    let mut d2 = out_i64()
    let p2 = d2.as_mut_ptr()
    assert_eq(run_case(true, p2), true)
    assert_eq(unsafe { *p2 }, 1)
    println("short-circuit-ok")
    return 0
}
""", "short_circuit_fallthrough_ok.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), "short-circuit-ok")

    # ── w19 FINDING-4: ? and catch precise @unique error payload ownership ──

    def test_w19_f4_try_unique_err_consumes_and_drops_once(self):
        res_bad = self.run_check("""
@unique
struct DropCounter { id: i64 }
fn bad() -> Result[i64, DropCounter] {
    let r: Result[i64, DropCounter] = Err(DropCounter { id: 1 })
    if r? == 1 {}
    let _ = r?
    return Ok(0)
}
fn main() -> i64 { return 0 }
""", "try_unique_err_reuse.kova")
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertIn("E0208", res_bad.stdout + res_bad.stderr)

        run = self.run_program("""
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn propagate_err(drops: *mut i64) -> Result[i64, DropCounter] {
    let r: Result[i64, DropCounter] = Err(DropCounter { id: 11, drops: drops })
    if r? == 1 {
        return Ok(1)
    }
    return Ok(0)
}

fn read_id(d: DropCounter) -> i64 {
    return d.id
}

fn borrow_ok_copy_err(r: Result[DropCounter, i64]) -> Result[i64, i64] {
    return Ok(read_id(r?))
}

fn borrow_ok_unique_err_ok_branch(drops: *mut i64) -> Result[i64, DropCounter] {
    let r: Result[DropCounter, DropCounter] = Ok(DropCounter { id: 29, drops: drops })
    let v = read_id(r?)
    return Ok(v)
}

fn borrow_ok_unique_err_err_branch(drops: *mut i64) -> Result[i64, DropCounter] {
    let r: Result[DropCounter, DropCounter] = Err(DropCounter { id: 37, drops: drops })
    let v = read_id(r?)
    return Ok(v)
}

fn borrow_orelse_unique(opt: Option[DropCounter], fallback: DropCounter) -> i64 {
    return (opt orelse fallback).id
}

fn main() -> i64 {
    let mut d1 = out_i64()
    let p1 = d1.as_mut_ptr()
    {
        let res = propagate_err(p1)
        match res {
            Ok(_) => assert(false),
            Err(e) => assert_eq(e.id, 11),
        }
    }
    assert_eq(unsafe { *p1 }, 1)

    let mut d2 = out_i64()
    let p2 = d2.as_mut_ptr()
    {
        let ok_r: Result[DropCounter, i64] = Ok(DropCounter { id: 23, drops: p2 })
        match borrow_ok_copy_err(ok_r) {
            Ok(v) => assert_eq(v, 23),
            Err(_) => assert(false),
        }
    }
    assert_eq(unsafe { *p2 }, 1)

    let mut d2b = out_i64()
    let p2b = d2b.as_mut_ptr()
    {
        match borrow_ok_unique_err_ok_branch(p2b) {
            Ok(v) => assert_eq(v, 29),
            Err(_) => assert(false),
        }
    }
    assert_eq(unsafe { *p2b }, 1)

    let mut d2c = out_i64()
    let p2c = d2c.as_mut_ptr()
    {
        match borrow_ok_unique_err_err_branch(p2c) {
            Ok(_) => assert(false),
            Err(e) => assert_eq(e.id, 37),
        }
    }
    assert_eq(unsafe { *p2c }, 1)

    let mut d3 = out_i64()
    let p3 = d3.as_mut_ptr()
    let mut d4 = out_i64()
    let p4 = d4.as_mut_ptr()
    {
        let o: Option[DropCounter] = Some(DropCounter { id: 1, drops: p3 })
        let fb = DropCounter { id: 2, drops: p4 }
        assert_eq(borrow_orelse_unique(o, fb), 1)
    }
    assert_eq(unsafe { *p3 }, 1)
    assert_eq(unsafe { *p4 }, 1)
    println("try-unique-ok")
    return 0
}
""", "try_unique_err_ok.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), "try-unique-ok")

    def test_w19_f4_catch_borrowed_vs_owned_unique_err(self):
        res_bad = self.run_check("""
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let r: Result[i64, DropCounter] = Err(DropCounter { id: 9 })
    r catch |e| {
        let _ = consume(e)
        0
    }
    return 0
}
fn main() -> i64 { return bad() }
""", "catch_borrowed_err_e0713.kova")
        self.assertNotEqual(res_bad.returncode, 0, res_bad.stdout + res_bad.stderr)
        self.assertIn("E0713", res_bad.stdout + res_bad.stderr)

        run = self.run_program("""
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn consume(move c: DropCounter) -> i64 { return c.id }

fn read_or_err_id(r: Result[i64, DropCounter]) -> i64 {
    let out = r catch |e| { e.id }
    return out
}

fn make_err(id: i64, drops: *mut i64) -> Result[i64, DropCounter] {
    return Err(DropCounter { id: id, drops: drops })
}

fn main() -> i64 {
    let mut d1 = out_i64()
    let p1 = d1.as_mut_ptr()
    let mut v1: i64 = 0
    {
        let r: Result[i64, DropCounter] = Err(DropCounter { id: 31, drops: p1 })
        let out = r catch |e| { consume(move e) }
        v1 = out
    }
    assert_eq(v1, 31)
    assert_eq(unsafe { *p1 }, 1)

    let mut d2 = out_i64()
    let p2 = d2.as_mut_ptr()
    {
        let r2: Result[i64, DropCounter] = Err(DropCounter { id: 41, drops: p2 })
        move r2 catch |e| {
            assert_eq(consume(move e), 41)
            0
        }
    }
    assert_eq(unsafe { *p2 }, 1)

    let mut d3 = out_i64()
    let p3 = d3.as_mut_ptr()
    let mut v3: i64 = 0
    {
        let r3: Result[i64, DropCounter] = Err(DropCounter { id: 51, drops: p3 })
        let out = r3 catch |e| { e.id }
        v3 = out
    }
    assert_eq(v3, 51)
    assert_eq(unsafe { *p3 }, 1)

    let mut d4 = out_i64()
    let p4 = d4.as_mut_ptr()
    {
        let r4: Result[i64, DropCounter] = Err(DropCounter { id: 61, drops: p4 })
        move r4 catch |e| { e.id }
    }
    assert_eq(unsafe { *p4 }, 1)

    let mut d5 = out_i64()
    let p5 = d5.as_mut_ptr()
    let mut v5: i64 = 0
    {
        let r5: Result[i64, DropCounter] = Err(DropCounter { id: 71, drops: p5 })
        v5 = read_or_err_id(r5)
    }
    assert_eq(v5, 71)
    assert_eq(unsafe { *p5 }, 1)

    let mut d6 = out_i64()
    let p6 = d6.as_mut_ptr()
    let v6 = make_err(81, p6) catch |e| { e.id }
    assert_eq(v6, 81)
    assert_eq(unsafe { *p6 }, 1)

    println("catch-unique-ok")
    return 0
}
""", "catch_owned_err_ok.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), "catch-unique-ok")

    def test_w19_f4_borrow_forwarding_catch_drop_and_e0713(self):
        bad_cases = (
            ("orelse_catch_borrowed_param_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt: Option[Result[i64, DropCounter]], fb: Result[i64, DropCounter]) -> i64 {
    if ((opt orelse fb) catch |e| { consume(move e) }) == 1 { return 1 }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("orelse_catch_local_non_consuming_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let opt: Option[Result[i64, DropCounter]] = Some(Err(DropCounter { id: 1 }))
    let fb: Result[i64, DropCounter] = Ok(2)
    if ((opt orelse fb) catch |e| { consume(move e) }) == 1 { return 1 }
    return 0
}
fn main() -> i64 { return bad() }
"""),
            ("try_catch_borrowed_param_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt: Option[Result[i64, DropCounter]]) -> Option[i64] {
    if (opt? catch |e| { consume(move e) }) == 1 { return Some(1) }
    return Some(0)
}
fn main() -> i64 { return 0 }
"""),
            ("try_catch_local_non_consuming_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> Option[i64] {
    let opt: Option[Result[i64, DropCounter]] = Some(Err(DropCounter { id: 1 }))
    if (opt? catch |e| { consume(move e) }) == 1 { return Some(1) }
    return Some(0)
}
fn main() -> i64 { return 0 }
"""),
            ("match_catch_borrowed_param_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(cond: bool, r1: Result[i64, DropCounter], r2: Result[i64, DropCounter]) -> i64 {
    if ((match cond { true => r1, false => r2 }) catch |e| { consume(move e) }) == 1 { return 1 }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("match_catch_local_non_consuming_consume", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(cond: bool) -> i64 {
    let r1: Result[i64, DropCounter] = Err(DropCounter { id: 1 })
    let r2: Result[i64, DropCounter] = Err(DropCounter { id: 2 })
    if ((match cond { true => r1, false => r2 }) catch |e| { consume(move e) }) == 1 { return 1 }
    return 0
}
fn main() -> i64 { return bad(true) }
"""),
        )
        for name, src in bad_cases:
            with self.subTest(case=name):
                res = self.run_check(src, f"{name}.kova")
                self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("E0713", res.stdout + res.stderr)

        program = """
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn read_orelse_catch_param(opt: Option[Result[i64, DropCounter]], fb: Result[i64, DropCounter]) -> i64 {
    if ((opt orelse fb) catch |e| { e.id }) == 7 {
        return 7
    }
    return 0
}

fn read_try_catch_local(drops: *mut i64) -> Option[i64] {
    let opt: Option[Result[i64, DropCounter]] = Some(Err(DropCounter { id: 13, drops: drops }))
    if (opt? catch |e| { e.id }) == 13 {
        return Some(13)
    }
    return Some(0)
}

fn read_try_unique_err_catch_local(is_outer_err: bool, drops: *mut i64) -> Result[i64, DropCounter] {
    let r: Result[Result[i64, DropCounter], DropCounter] = if is_outer_err {
        Err(DropCounter { id: 19, drops: drops })
    } else {
        Ok(Err(DropCounter { id: 23, drops: drops }))
    }
    if (r? catch |e| { e.id }) == 23 {
        return Ok(23)
    }
    return Ok(0)
}

fn main() -> i64 {
    // 1) (opt orelse fb) catch |e| in non-consuming condition (opt = Some(Err(...)))
    let mut d1 = out_i64()
    let p1 = d1.as_mut_ptr()
    let mut hit1: i64 = 0
    {
        let opt: Option[Result[i64, DropCounter]] = Some(Err(DropCounter { id: 1, drops: p1 }))
        let fb: Result[i64, DropCounter] = Ok(2)
        if ((opt orelse fb) catch |e| { e.id }) == 1 {
            hit1 = 1
        }
    }
    assert_eq(hit1, 1)
    assert_eq(unsafe { *p1 }, 1)

    // 2) (opt orelse fb) catch |e| in non-consuming condition (opt = None, fb = Err(...))
    let mut d2 = out_i64()
    let p2 = d2.as_mut_ptr()
    let mut hit2: i64 = 0
    {
        let opt: Option[Result[i64, DropCounter]] = None
        let fb: Result[i64, DropCounter] = Err(DropCounter { id: 5, drops: p2 })
        if ((opt orelse fb) catch |e| { e.id }) == 5 {
            hit2 = 5
        }
    }
    assert_eq(hit2, 5)
    assert_eq(unsafe { *p2 }, 1)

    // 3) Borrowed param (opt orelse fb) catch |e| read-only
    let mut d3 = out_i64()
    let p3 = d3.as_mut_ptr()
    {
        let opt: Option[Result[i64, DropCounter]] = Some(Err(DropCounter { id: 7, drops: p3 }))
        let fb: Result[i64, DropCounter] = Ok(0)
        assert_eq(read_orelse_catch_param(opt, fb), 7)
    }
    assert_eq(unsafe { *p3 }, 1)

    // 4) opt? catch |e| in non-consuming condition
    let mut d4 = out_i64()
    let p4 = d4.as_mut_ptr()
    match read_try_catch_local(p4) {
        Some(v) => assert_eq(v, 13),
        None => assert(false),
    }
    assert_eq(unsafe { *p4 }, 1)

    // 5) r? catch |e| with @unique outer Err on both Ok(Err) and Err branches
    let mut d5a = out_i64()
    let p5a = d5a.as_mut_ptr()
    match read_try_unique_err_catch_local(false, p5a) {
        Ok(v) => assert_eq(v, 23),
        Err(_) => assert(false),
    }
    assert_eq(unsafe { *p5a }, 1)

    let mut d5b = out_i64()
    let p5b = d5b.as_mut_ptr()
    {
        match read_try_unique_err_catch_local(true, p5b) {
            Ok(_) => assert(false),
            Err(e) => assert_eq(e.id, 19),
        }
    }
    assert_eq(unsafe { *p5b }, 1)

    // 6) Consuming (opt orelse fb) catch |e| with @unique Ok and @unique Err drops every value once
    let mut d6a = out_i64()
    let p6a = d6a.as_mut_ptr()
    let mut d6b = out_i64()
    let p6b = d6b.as_mut_ptr()
    let mut d6c = out_i64()
    let p6c = d6c.as_mut_ptr()
    {
        let opt: Option[Result[DropCounter, DropCounter]] = Some(Err(DropCounter { id: 31, drops: p6a }))
        let fb: Result[DropCounter, DropCounter] = Ok(DropCounter { id: 32, drops: p6b })
        let out: DropCounter = (opt orelse fb) catch |e| { DropCounter { id: e.id + 100, drops: p6c } }
        assert_eq(out.id, 131)
    }
    assert_eq(unsafe { *p6a }, 1)
    assert_eq(unsafe { *p6b }, 1)
    assert_eq(unsafe { *p6c }, 1)

    // 7) (match cond { true => r1, false => r2 }) catch |e| in non-consuming condition
    let mut d7a = out_i64()
    let p7a = d7a.as_mut_ptr()
    let mut d7b = out_i64()
    let p7b = d7b.as_mut_ptr()
    let mut hit7: i64 = 0
    {
        let cond = true
        let r1: Result[i64, DropCounter] = Err(DropCounter { id: 41, drops: p7a })
        let r2: Result[i64, DropCounter] = Err(DropCounter { id: 42, drops: p7b })
        if ((match cond { true => r1, false => r2 }) catch |e| { e.id }) == 41 {
            hit7 = 41
        }
    }
    assert_eq(hit7, 41)
    assert_eq(unsafe { *p7a }, 1)
    assert_eq(unsafe { *p7b }, 1)

    println("borrow-forward-catch-ok")
    return 0
}
"""
        run = self.run_program(program, "borrow_forward_catch_default.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.strip(), "borrow-forward-catch-ok")

        san = self.run_program_sanitize_mem(program, "borrow_forward_catch_sanitize_mem.kova")
        self.assertEqual(san.returncode, 0, san.stdout + san.stderr)
        self.assertEqual(san.stdout.strip(), "borrow-forward-catch-ok")


if __name__ == "__main__":
    unittest.main()
