"""KOV-2138: Unified Copy capability derivation & @unique propagation tests.

Verifies the authoritative Copy-capability query (`hir_copy_capability_in_fn`) across:
- Positive Copy derivation (scalars, structs, tuples, fixed arrays, enums, Option/Result,
  shared slices, T: Copy generics, @derive(Copy))
- Unknown (`HIR_COPY_UNKNOWN`) vs Proven Non-Copy (`HIR_COPY_PROVEN_NON_COPY`)
- Explicit tightening (@unique, whole-type Drop, manual `impl Copy` rejection)
- Non-Copy traps (hidden/private unique fields local & cross-package, type aliases,
  @repr(transparent), empty Vec, zero-length arrays, Option::None, enum unit variant
  with non-Copy sibling variant, exclusive projections []mut T / &mut T, once/mut fn, dyn)
- Invariance across array length, target bit-width, optimization level, and cost/size
- Non-substitution matrix against BitwiseCopy, NoDrop, Send/Sync, Clone, ABI size, final use
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def compiler_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    for cand in (
        ROOT / "build" / "kov2138" / "kova.exe",
        ROOT / "build" / "kova.exe",
        ROOT / "build" / "kova",
    ):
        if cand.exists():
            return cand.resolve()
    return (ROOT / "build" / "kova").resolve()


class Kov2138CopyCapabilityTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_SOURCE_ROOT"] = str(ROOT)
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        return env

    def run_check(
        self,
        source: str,
        *,
        extra_args: list[str] | None = None,
        name: str = "case.kova",
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kov2138-") as tmp:
            src = Path(tmp) / name
            src.write_text(source, encoding="utf-8")
            cmd = [str(compiler_bin()), "check", str(src)]
            if extra_args:
                cmd.extend(extra_args)
            return subprocess.run(
                cmd,
                cwd=tmp,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=120,
            )

    def run_check_files(
        self,
        files: dict[str, str],
        entry: str = "main.kova",
        extra_args: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kov2138-multi-") as tmp:
            root = Path(tmp)
            for rel, content in files.items():
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8")
            cmd = [str(compiler_bin()), "check", str(root / entry)]
            if extra_args:
                cmd.extend(extra_args)
            return subprocess.run(
                cmd,
                cwd=tmp,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=120,
            )

    def assert_ok(self, res: subprocess.CompletedProcess[str], ctx: str = "") -> None:
        self.assertEqual(
            res.returncode,
            0,
            f"expected check success ({ctx}), got rc={res.returncode}\n"
            f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )

    def assert_err(
        self,
        res: subprocess.CompletedProcess[str],
        code: str | None = None,
        ctx: str = "",
    ) -> None:
        out = res.stdout + res.stderr
        self.assertNotEqual(
            res.returncode,
            0,
            f"expected check failure ({ctx}), got rc=0\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}",
        )
        if code is not None:
            self.assertIn(
                code,
                out,
                f"expected diagnostic {code} ({ctx}), got:\n{out}",
            )

    # ── 1. Positive Copy Capability Derivation ──

    def test_positive_copy_primitives_aggregates_and_generics(self):
        src = """\
package main

@derive(Copy)
struct Point {
    x: i64,
    y: i64,
}

@derive(Copy)
enum Axis {
    Empty,
    One(i32),
    Two(Point, bool),
}

struct Wrap[T] {
    v: T,
    tag: u8,
}

fn req_copy[T: Copy](x: T) -> (T, T) {
    let pair = (x, x)
    let arr = [x; 2]
    let _ = arr
    return pair
}

fn dup_wrap_field[T: Copy](w: Wrap[T]) -> (T, T) {
    return (w.v, w.v)
}

fn dup_tuple_field[T: Copy](t: (T, i64)) -> (T, T) {
    return (t.0, t.0)
}

fn loop_copy[T: Copy](x: T) -> T {
    let mut last = x
    for _ in 0..3 {
        let copy = x
        last = copy
    }
    return last
}

fn accept_shared_slice(s: []i64) -> ([]i64, []i64) {
    return req_copy(s)
}

fn main() -> void {
    let _ = req_copy(42)
    let _ = req_copy(true)
    let _ = req_copy(Point { x: 1, y: 2 })
    let _ = req_copy((1, true, Point { x: 3, y: 4 }))
    let _ = req_copy([0; 0])
    let _ = req_copy([1, 2, 3, 4])
    let _ = req_copy(Axis.Two(Point { x: 5, y: 6 }, false))
    let opt: Option[Point] = Some(Point { x: 7, y: 8 })
    let _ = req_copy(opt)
    let res: Result[Point, i64] = Ok(Point { x: 9, y: 10 })
    let _ = req_copy(res)
    let w = Wrap[Point] { v: Point { x: 1, y: 2 }, tag: 1 }
    let _ = req_copy(w)
    let _ = dup_wrap_field(w)
    let _ = dup_tuple_field((Point { x: 1, y: 2 }, 99))
    let _ = loop_copy(Point { x: 2, y: 3 })
    let backing = [10, 20, 30]
    let _ = accept_shared_slice(backing[0..2])
}
"""
        self.assert_ok(self.run_check(src), "positive Copy cases")

    # ── 2. Unknown (`HIR_COPY_UNKNOWN`) Generic Must Never Be Assumed Copy ──

    def test_unknown_generic_double_consume_tuple_rejected(self):
        src = """\
package main

fn dup[T](x: T) -> (T, T) {
    return (x, x)
}

fn main() -> void {
    let _ = dup(1)
}
"""
        self.assert_err(self.run_check(src), "E0208", "unconstrained generic (x, x)")

    def test_unknown_generic_double_bind_rejected(self):
        src = """\
package main

fn bad[T](x: T) -> T {
    let a = x
    let b = x
    let _ = a
    return b
}

fn main() -> void {
    let _ = bad(1)
}
"""
        self.assert_err(self.run_check(src), "E0208", "unconstrained generic let a=x; let b=x")

    def test_unknown_generic_array_repeat_rejected(self):
        src = """\
package main

fn rep[T](x: T) -> [2]T {
    return [x; 2]
}

fn main() -> void {
    let _ = rep(1)
}
"""
        self.assert_err(self.run_check(src), "E0713", "unconstrained generic [x; 2]")

    def test_unknown_generic_struct_and_tuple_field_double_consume(self):
        bad_struct = """\
package main

struct Wrap[T] { v: T, n: i64 }

fn bad[T](w: Wrap[T]) -> (T, T) {
    return (w.v, w.v)
}

fn main() -> void {
    let _ = bad(Wrap[i64] { v: 1, n: 2 })
}
"""
        self.assert_err(self.run_check(bad_struct), "E0208", "Wrap[T] double field move")

        ok_struct = """\
package main

struct Wrap[T] { v: T, n: i64 }

fn ok[T](w: Wrap[T]) -> (T, i64) {
    return (w.v, w.n)
}

fn main() -> void {
    let _ = ok(Wrap[i64] { v: 1, n: 2 })
}
"""
        self.assert_ok(self.run_check(ok_struct), "Wrap[T] disjoint field move")

        bad_tuple = """\
package main

fn bad[T](t: (T, i64)) -> (T, T) {
    return (t.0, t.0)
}

fn main() -> void {
    let _ = bad((1, 2))
}
"""
        self.assert_err(self.run_check(bad_tuple), "E0208", "(T, i64) double .0 move")

        ok_tuple = """\
package main

fn ok[T](t: (T, i64)) -> (T, i64) {
    return (t.0, t.1)
}

fn main() -> void {
    let _ = ok((1, 2))
}
"""
        self.assert_ok(self.run_check(ok_tuple), "(T, i64) disjoint .0/.1 move")

    def test_unknown_generic_loop_move_rejected(self):
        move_param_src = """\
package main

fn take[T](move x: T) -> void {
    let _ = x
}

fn bad[T](move x: T) -> void {
    for _ in 0..2 {
        take(move x)
    }
}

fn main() -> void {
    bad(1)
}
"""
        self.assert_err(self.run_check(move_param_src), "E0208", "unconstrained generic moved via take(move x) in loop")

        let_bind_src = """\
package main

fn bad[T](x: T) -> void {
    for _ in 0..2 {
        let y = x
        let _ = y
    }
}

fn main() -> void {
    bad(1)
}
"""
        self.assert_err(self.run_check(let_bind_src), "E0208", "unconstrained generic consumed by let binding in loop")

        borrow_call_src = """\
package main

fn borrow_only[T](x: T) -> void {
    let _ = x
}

fn ok[T](x: T) -> void {
    for _ in 0..2 {
        borrow_only(x)
    }
}

fn main() -> void {
    ok(1)
}
"""
        self.assert_ok(self.run_check(borrow_call_src), "read-only borrow call in loop is allowed")

    def test_unknown_generic_cannot_call_copy_bound_callee(self):
        src = """\
package main

fn req_copy[T: Copy](x: T) -> T {
    return x
}

fn relay[T](x: T) -> T {
    return req_copy(x)
}

fn main() -> void {
    let _ = relay(1)
}
"""
        self.assert_err(self.run_check(src), "E0913", "unconstrained T passed to T: Copy")

    # ── 3. Explicit Tightening, Whole-Type Drop & Fraudulent Copy Impls ──

    def test_explicit_unique_and_whole_type_drop_block_copy(self):
        unique_src = """\
package main

@unique
struct Token { id: i64 }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(Token { id: 1 })
}
"""
        self.assert_err(self.run_check(unique_src), "E0210", "@unique fails T: Copy")

        drop_src = """\
package main

struct Guard { fd: i64 }
impl Drop for Guard {
    fn drop(mut self) -> void {
        let _ = self.fd
    }
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(Guard { fd: 3 })
}
"""
        self.assert_err(self.run_check(drop_src), "E0210", "impl Drop fails T: Copy")

        derive_drop_src = """\
package main

@derive(Copy)
struct Guard { fd: i64 }
impl Drop for Guard {
    fn drop(mut self) -> void {
        let _ = self.fd
    }
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(derive_drop_src), "E0827", "@derive(Copy) on impl Drop")

        manual_copy_src = """\
package main

@unique
struct Token { id: i64 }

impl Copy for Token {}

fn main() -> void {}
"""
        self.assert_err(self.run_check(manual_copy_src), "E0827", "manual impl Copy on @unique")

    # ── 4. Non-Copy Traps That Must Never Grant Copy ──

    def test_hidden_unique_field_local_and_cross_package(self):
        local_src = """\
package main

@unique
struct InnerCap { id: i64 }

pub struct OpaqueBox {
    hidden: InnerCap,
    pub tag: i64,
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(OpaqueBox { hidden: InnerCap { id: 1 }, tag: 2 })
}
"""
        self.assert_err(self.run_check(local_src), "E0210", "local hidden unique field")

        cross_pkg_files = {
            "capmod/capmod.kova": """\
package capmod

@unique
struct Secret { id: i64 }

pub struct Handle {
    secret: Secret,
    pub tag: i64,
}

pub fn make_handle() -> Handle {
    return Handle { secret: Secret { id: 7 }, tag: 1 }
}
""",
            "main.kova": """\
package main
import capmod.{Handle, make_handle}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let h = make_handle()
    req_copy(h)
}
""",
        }
        self.assert_err(
            self.run_check_files(cross_pkg_files),
            "E0210",
            "cross-package hidden unique field",
        )

    def test_type_alias_and_transparent_layout_preserve_non_copy(self):
        alias_src = """\
package main

@unique
struct Cap { id: i64 }
type CapAlias = Cap

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let c: CapAlias = Cap { id: 1 }
    req_copy(c)
}
"""
        self.assert_err(self.run_check(alias_src), "E0210", "type alias over @unique")

        transparent_src = """\
package main

@unique
struct Cap { id: i64 }

@repr(transparent)
struct TransparentCap {
    inner: Cap,
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(TransparentCap { inner: Cap { id: 1 } })
}
"""
        self.assert_err(
            self.run_check(transparent_src),
            "E0210",
            "@repr(transparent) over @unique",
        )

    def test_empty_vec_zero_len_array_none_and_enum_unit_variant_never_grant_copy(self):
        empty_vec_src = """\
package main
import std.collections.vec.{Vec}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let v: Vec[i64] = Vec[i64].new()
    req_copy(v)
}
"""
        self.assert_err(self.run_check(empty_vec_src), "E0210", "empty Vec[i64] is non-Copy")

        zero_arr_unique_src = """\
package main

@unique
struct Cap { id: i64 }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let a: [0]Cap = []
    req_copy(a)
}
"""
        self.assert_err(self.run_check(zero_arr_unique_src), "E0210", "[0]Cap is non-Copy")

        zero_arr_string_src = """\
package main

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let a: [0]String = []
    req_copy(a)
}
"""
        self.assert_err(self.run_check(zero_arr_string_src), "E0210", "[0]String is non-Copy")

        opt_none_src = """\
package main

@unique
struct Cap { id: i64 }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let o: Option[Cap] = None
    req_copy(o)
}
"""
        self.assert_err(self.run_check(opt_none_src), "E0210", "Option[Cap]::None is non-Copy")

        enum_unit_variant_src = """\
package main

@unique
struct Cap { id: i64 }

enum MaybeCap {
    Empty,
    Full(Cap),
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let e = MaybeCap.Empty
    req_copy(e)
}
"""
        self.assert_err(
            self.run_check(enum_unit_variant_src),
            "E0210",
            "enum unit variant when another variant holds @unique",
        )

        enum_string_variant_src = """\
package main

enum GenericPayload[T] {
    Val(T),
    Text(String),
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad[T: Copy](x: GenericPayload[T]) -> void {
    req_copy(x)
}

fn main() -> void {
    bad(GenericPayload[i64].Val(1))
}
"""
        self.assert_err(
            self.run_check(enum_string_variant_src),
            "E0913",
            "GenericPayload[T: Copy] still non-Copy because sibling variant holds String",
        )

        concrete_enum_string_variant_src = """\
package main

enum GenericPayload[T] {
    Val(T),
    Text(String),
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(GenericPayload[i64].Val(1))
}
"""
        self.assert_err(
            self.run_check(concrete_enum_string_variant_src),
            "E0210",
            "concrete GenericPayload[i64].Val(1) still non-Copy because sibling variant holds String",
        )

    def test_exclusive_projections_and_non_copy_callables_blocked(self):
        mut_slice_src = """\
package main

struct MutView { buf: []mut i64 }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(s: []mut i64) -> void {
    req_copy(MutView { buf: s })
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(mut_slice_src), "E0210", "[]mut i64 wrapper is non-Copy")

        mut_slice_repeat_src = """\
package main

fn bad(s: []mut i64) -> [2]([]mut i64) {
    return [s; 2]
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(mut_slice_repeat_src), "E0713", "[[]mut i64; 2] rejected")

        zero_mut_slice_arr_src = """\
package main

struct ZeroMut { arr: [0]([]mut i64) }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    req_copy(ZeroMut { arr: [] })
}
"""
        self.assert_err(self.run_check(zero_mut_slice_arr_src), "E0210", "[0]([]mut i64) is non-Copy")

        dyn_src = """\
package main

trait Reader {
    fn read(self) -> i64
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(r: dyn Reader) -> void {
    req_copy(r)
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(dyn_src), "E0210", "dyn Trait is non-Copy")

        mut_ref_src = """\
package main

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(r: ref mut i64) -> void {
    req_copy(r)
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(mut_ref_src), "E0210", "ref mut i64 is non-Copy")

        once_fn_src = """\
package main

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(f: once fn() -> i64) -> void {
    req_copy(f)
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(once_fn_src), "E0210", "once fn is non-Copy")

        mut_fn_src = """\
package main

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(f: mut fn() -> i64) -> void {
    req_copy(f)
}

fn main() -> void {}
"""
        self.assert_err(self.run_check(mut_fn_src), "E0210", "mut fn is non-Copy")

    # ── 5. Invariance Across Array Length, Target Bit-Width, Opt Level & Size/Cost ──

    def test_invariance_array_length_target_opt_and_size(self):
        pos_src = """\
package main

@derive(Copy)
struct SmallBuf { data: [1]u8 }

@derive(Copy)
struct ZeroBuf { data: [0]u8 }

@derive(Copy)
struct LargeBuf { data: [4096]u8 }

@derive(Copy)
struct HugeBuf { data: [65536]u8 }

fn req_copy[T: Copy](x: T) -> (T, T) {
    return (x, x)
}

fn main() -> void {
    let _ = req_copy(ZeroBuf { data: [] })
    let _ = req_copy(SmallBuf { data: [1] })
    let _ = req_copy(LargeBuf { data: [0; 4096] })
    let _ = req_copy(HugeBuf { data: [0; 65536] })
}
"""
        neg_src = """\
package main

@unique
struct Cap { id: i64 }

struct ArrCap0 { data: [0]Cap }
struct ArrCap64 { data: [64]Cap }

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad0(a: ArrCap0) -> void { req_copy(a) }
fn bad64(a: ArrCap64) -> void { req_copy(a) }

fn main() -> void {}
"""
        matrix = [
            ("native-debug", []),
            ("native-release", ["--release"]),
            ("wasm32-debug", ["--target=wasm32-unknown-unknown"]),
            ("wasm32-release", ["--target=wasm32-unknown-unknown", "--release"]),
        ]
        for label, flags in matrix:
            self.assert_ok(self.run_check(pos_src, extra_args=flags), f"pos invariance {label}")
            self.assert_err(self.run_check(neg_src, extra_args=flags), "E0210", f"neg invariance {label}")

    # ── 6. Non-Substitution Matrix (BitwiseCopy, NoDrop, Send/Sync, Clone, Final Use) ──

    def test_non_substitution_matrix(self):
        cases = [
            (
                "NoDrop generic bound cannot substitute for Copy",
                """\
package main
fn req_copy[T: Copy](x: T) -> void { let _ = x }
fn bad[T: NoDrop](x: T) -> void { req_copy(x) }
fn main() -> void { bad(1) }
""",
                "E0913",
            ),
            (
                "Send+Sync generic bound cannot substitute for Copy",
                """\
package main
fn req_copy[T: Copy](x: T) -> void { let _ = x }
fn bad[T: Send + Sync](x: T) -> void { req_copy(x) }
fn main() -> void { bad(1) }
""",
                "E0913",
            ),
            (
                "Clone generic bound cannot substitute for Copy",
                """\
package main
import std.derive.{Clone}
fn req_copy[T: Copy](x: T) -> void { let _ = x }
fn bad[T: Clone](x: T) -> void { req_copy(x) }
fn main() -> void {}
""",
                "E0913",
            ),
            (
                "BitwiseCopy generic bound cannot substitute for Copy",
                """\
package main
trait BitwiseCopy {}
fn req_copy[T: Copy](x: T) -> void { let _ = x }
fn bad[T: BitwiseCopy](x: T) -> void { req_copy(x) }
fn main() -> void {}
""",
                "E0913",
            ),
            (
                "Concrete impl Clone (even tiny 8-byte final use) cannot substitute for Copy",
                """\
package main
import std.derive.{Clone}

@unique
struct TinyCloneable { v: i64 }
impl Clone for TinyCloneable {
    fn clone(self) -> TinyCloneable {
        return TinyCloneable { v: self.v }
    }
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let t = TinyCloneable { v: 1 }
    req_copy(t)
}
""",
                "E0210",
            ),
            (
                "Concrete NoDrop exclusive slice cannot substitute for Copy",
                """\
package main

fn req_nodrop[T: NoDrop](x: T) -> void { let _ = x }
fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn bad(s: []mut i64) -> void {
    req_nodrop(s)
    req_copy(s)
}

fn main() -> void {}
""",
                "E0210",
            ),
            (
                "Copy cannot substitute for Send or Sync",
                """\
package main

@thread_bound
struct LocalCopy { v: i64 }

fn req_copy[T: Copy](x: T) -> void { let _ = x }
fn req_send[T: Send](x: T) -> void { let _ = x }

fn main() -> void {
    let x = LocalCopy { v: 1 }
    req_copy(x)
    req_send(x)
}
""",
                "E0210",
            ),
            (
                "Generic T: Copy cannot substitute for Send",
                """\
package main
fn req_send[T: Send](x: T) -> void { let _ = x }
fn bad[T: Copy](x: T) -> void { req_send(x) }
fn main() -> void { bad(1) }
""",
                "E0913",
            ),
        ]
        for label, src, code in cases:
            with self.subTest(label=label):
                self.assert_err(self.run_check(src), code, label)

    # ── 7. R1-P2: Generic Instantiation Copy Sensitivity (Value vs Borrow/Ghost/Unused Params) ──

    def test_generic_inst_copy_only_depends_on_copy_sensitive_type_params(self):
        pos_src = """\
package main

@unique
struct Cap { id: i64 }

// Forward-referenced enclosing struct before BorrowPair declaration.
@derive(Copy)
struct EnclosingBefore {
    pair: BorrowPair[i32, String],
}

struct BorrowPair[T, U] {
    a: T,
    b: []U,
}

@derive(Copy)
struct EnclosingAfter {
    pair: BorrowPair[i32, String],
}

@derive(Copy)
struct EnclosingUniqueSlice {
    pair: BorrowPair[i32, Cap],
}

struct PhantomOnly[T] {
    @ghost marker: T,
    id: i64,
}

struct UnusedParam[T] {
    id: i64,
}

fn req_copy[T: Copy](x: T) -> (T, T) {
    return (x, x)
}

fn check_slices(ss: []String, cs: []Cap) -> void {
    let bp = BorrowPair[i32, String] { a: 7, b: ss }
    let _ = req_copy(bp)
    let _ = req_copy(EnclosingBefore { pair: bp })
    let _ = req_copy(EnclosingAfter { pair: bp })
    let bu = BorrowPair[i32, Cap] { a: 9, b: cs }
    let _ = req_copy(bu)
    let _ = req_copy(EnclosingUniqueSlice { pair: bu })
    let _ = req_copy(UnusedParam[String] { id: 1 })
    let _ = req_copy(UnusedParam[Cap] { id: 2 })
}

fn main() -> void {
    let empty_s: [0]String = []
    let empty_c: [0]Cap = []
    check_slices(empty_s.as_slice(), empty_c.as_slice())
}
"""
        self.assert_ok(
            self.run_check(pos_src),
            "BorrowPair[i32, String] / [i32, Cap] and enclosing structs must be Copy",
        )

        neg_direct_str = """\
package main

struct BorrowPair[T, U] {
    a: T,
    b: []U,
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let nums = [1, 2]
    let bp = BorrowPair[String, i32] { a: "hi", b: nums.as_slice() }
    req_copy(bp)
}
"""
        self.assert_err(
            self.run_check(neg_direct_str),
            "E0210",
            "BorrowPair[String, i32] must remain non-Copy",
        )

        neg_enclosing_str = """\
package main

struct BorrowPair[T, U] {
    a: T,
    b: []U,
}

struct EnclosingBad {
    pair: BorrowPair[String, i32],
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let nums = [1, 2]
    let eb = EnclosingBad { pair: BorrowPair[String, i32] { a: "hi", b: nums.as_slice() } }
    req_copy(eb)
}
"""
        self.assert_err(
            self.run_check(neg_enclosing_str),
            "E0210",
            "EnclosingBad wrapping BorrowPair[String, i32] must remain non-Copy",
        )

        neg_enclosing_derive = """\
package main

struct BorrowPair[T, U] {
    a: T,
    b: []U,
}

@derive(Copy)
struct EnclosingBad {
    pair: BorrowPair[String, i32],
}

fn main() -> void {}
"""
        self.assert_err(
            self.run_check(neg_enclosing_derive),
            "E0827",
            "@derive(Copy) on EnclosingBad wrapping BorrowPair[String, i32] must fail",
        )

        neg_unique_val = """\
package main

@unique
struct Cap { id: i64 }

struct BorrowPair[T, U] {
    a: T,
    b: []U,
}

fn req_copy[T: Copy](x: T) -> void { let _ = x }

fn main() -> void {
    let nums = [1, 2]
    let bp = BorrowPair[Cap, i32] { a: Cap { id: 1 }, b: nums.as_slice() }
    req_copy(bp)
}
"""
        self.assert_err(
            self.run_check(neg_unique_val),
            "E0210",
            "BorrowPair[Cap, i32] with @unique value param must remain non-Copy",
        )


if __name__ == "__main__":
    unittest.main()
