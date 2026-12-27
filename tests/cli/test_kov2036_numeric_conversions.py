"""Regression suite for KOV-2036: unified numeric conversions (to, try_to, narrow, lossy_to, truncate)."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


def _extract_fn_ir(ir: str, name_fragment: str) -> str:
    pattern = re.compile(
        r"(define\b[^\n]*?" + re.escape(name_fragment) + r"[^\n]*\{.*?\n\})",
        re.DOTALL,
    )
    match = pattern.search(ir)
    if not match:
        raise AssertionError(f"function matching {name_fragment!r} not found in LLVM IR")
    return match.group(1)


RUNTIME_MATRIX_PROGRAM = """\
extern "C" fn getchar() -> i32

fn rt_zero_i64() -> i64 {
    let raw = unsafe { getchar() }
    return builtin.to[i64](raw)
}

fn hide_i64(v: i64, z: i64) -> i64 { return v ^ z }
fn hide_u64(v: u64, z: i64) -> u64 { return v ^ builtin.lossy_to[u64](z) }
fn hide_i32(v: i32, z: i64) -> i32 { return v ^ builtin.lossy_to[i32](z) }
fn hide_u32(v: u32, z: i64) -> u32 { return v ^ builtin.lossy_to[u32](z) }
fn hide_f64(v: f64, z: i64) -> f64 {
    let bits = builtin.bitcast[u64](v) ^ builtin.lossy_to[u64](z)
    return builtin.bitcast[f64](bits)
}
fn hide_f32(v: f32, z: i64) -> f32 {
    let bits = builtin.bitcast[u32](v) ^ builtin.lossy_to[u32](z)
    return builtin.bitcast[f32](bits)
}

// Compile-time constants and const fn parity helpers
const C_I64_TO_U32_NEG1_TRY: Option[u32] = builtin.try_to[u32](-1)
const C_I64_TO_U32_ZERO_TRY: Option[u32] = builtin.try_to[u32](0)
const C_I64_TO_U32_MAX_TRY: Option[u32] = builtin.try_to[u32](4294967295)
const C_I64_TO_U32_OVER_TRY: Option[u32] = builtin.try_to[u32](4294967296)
const C_I64_TO_U32_NEG1_LOSSY: u32 = builtin.lossy_to[u32](-1)
const C_I64_TO_U32_OVER_LOSSY: u32 = builtin.lossy_to[u32](4294967296)
const C_I64_TO_U32_MAX_NARROW: u32 = builtin.narrow[u32](4294967295)

const C_U64_TO_I64_ZERO_TRY: Option[i64] = builtin.try_to[i64](0 as u64)
const C_U64_TO_I64_MAX_TRY: Option[i64] = builtin.try_to[i64](9223372036854775807 as u64)
const C_U64_TO_I64_HI_TRY: Option[i64] = builtin.try_to[i64](9223372036854775808 as u64)
const C_U64_TO_I64_UMAX_TRY: Option[i64] = builtin.try_to[i64](18446744073709551615 as u64)
const C_U64_TO_I64_HI_LOSSY: i64 = builtin.lossy_to[i64](9223372036854775808 as u64)
const C_U64_TO_I64_UMAX_LOSSY: i64 = builtin.lossy_to[i64](18446744073709551615 as u64)

const C_I64_2P53_TRY: Option[f64] = builtin.try_to[f64](9007199254740992)
const C_I64_2P53P1_TRY: Option[f64] = builtin.try_to[f64](9007199254740993)
const C_I64_2P53P1_LOSSY: f64 = builtin.lossy_to[f64](9007199254740993)
const C_U64_2P53_TRY: Option[f64] = builtin.try_to[f64](9007199254740992 as u64)
const C_U64_2P53P1_TRY: Option[f64] = builtin.try_to[f64](9007199254740993 as u64)
const C_U64_MAX_TRY_F64: Option[f64] = builtin.try_to[f64](18446744073709551615 as u64)
const C_I64_MAX_TRY_F64: Option[f64] = builtin.try_to[f64](9223372036854775807)

const C_F64_POS_FRAC_TRY: Option[i64] = builtin.try_to[i64](1.5)
const C_F64_NEG_FRAC_TRY: Option[i64] = builtin.try_to[i64](-1.5)
const C_F64_NEG_ZERO_I64_TRY: Option[i64] = builtin.try_to[i64](-0.0)
const C_F64_NEG_ZERO_U32_TRY: Option[u32] = builtin.try_to[u32](-0.0)
const C_F64_NAN_TRY: Option[i64] = builtin.try_to[i64](0.0 / 0.0)
const C_F64_PINF_TRY: Option[i64] = builtin.try_to[i64](1.0 / 0.0)
const C_F64_NINF_TRY: Option[i64] = builtin.try_to[i64](-1.0 / 0.0)
const C_F64_OOR_U8_TRY: Option[u8] = builtin.try_to[u8](256.0)
const C_F64_POS_FRAC_LOSSY: i64 = builtin.lossy_to[i64](1.5)
const C_F64_NEG_FRAC_LOSSY: i64 = builtin.lossy_to[i64](-1.5)
const C_F64_NEG_HALF_U32_LOSSY: u32 = builtin.lossy_to[u32](-0.5)
const C_F64_NEG128_9_I8_LOSSY: i8 = builtin.lossy_to[i8](-128.9)

const fn ct_i64_to_u32_or(x: i64, fallback: u32) -> u32 {
    return builtin.try_to[u32](x) ?? fallback
}

const fn ct_f64_to_i64_or(x: f64, fallback: i64) -> i64 {
    return builtin.try_to[i64](x) ?? fallback
}

const fn ct_i64_to_f64_ok(x: i64) -> bool {
    return builtin.try_to[f64](x).is_some()
}

const C_FN_U32_NEG1: u32 = ct_i64_to_u32_or(-1, 77)
const C_FN_U32_MAX: u32 = ct_i64_to_u32_or(4294967295, 77)
const C_FN_U32_OVER: u32 = ct_i64_to_u32_or(4294967296, 77)
const C_FN_F64_EXACT: i64 = ct_f64_to_i64_or(-0.0, 99)
const C_FN_F64_FRAC: i64 = ct_f64_to_i64_or(1.5, 99)
const C_FN_F64_NAN: i64 = ct_f64_to_i64_or(0.0 / 0.0, 99)
const C_FN_2P53_OK: bool = ct_i64_to_f64_ok(9007199254740992)
const C_FN_2P53P1_OK: bool = ct_i64_to_f64_ok(9007199254740993)

struct Counter {
    calls: i64,
}

impl Counter {
    fn next_i64(mut self, v: i64) -> i64 {
        self.calls += 1
        return v
    }
    fn next_u8(mut self, v: u8) -> u8 {
        self.calls += 1
        return v
    }
    fn next_u64(mut self, v: u64) -> u64 {
        self.calls += 1
        return v
    }
    fn next_f64(mut self, v: f64) -> f64 {
        self.calls += 1
        return v
    }
}

fn main() -> i64 {
    let z = rt_zero_i64()

    // 1. i64 -> u32 boundary matrix (-1, 0, u32::MAX, u32::MAX + 1)
    let neg1 = hide_i64(-1, z)
    let zero_i = hide_i64(0, z)
    let u32_max_i = hide_i64(4294967295, z)
    let u32_over_i = hide_i64(4294967296, z)

    assert(builtin.try_to[u32](neg1).is_none())
    assert(C_I64_TO_U32_NEG1_TRY.is_none())
    assert(C_FN_U32_NEG1 == 77)
    assert((builtin.try_to[u32](zero_i) ?? 99) == 0)
    assert((C_I64_TO_U32_ZERO_TRY ?? 99) == 0)
    assert((builtin.try_to[u32](u32_max_i) ?? 0) == 4294967295)
    assert((C_I64_TO_U32_MAX_TRY ?? 0) == 4294967295)
    assert(C_FN_U32_MAX == 4294967295)
    assert(builtin.try_to[u32](u32_over_i).is_none())
    assert(C_I64_TO_U32_OVER_TRY.is_none())
    assert(C_FN_U32_OVER == 77)

    assert(builtin.lossy_to[u32](neg1) == 4294967295)
    assert(C_I64_TO_U32_NEG1_LOSSY == 4294967295)
    assert(builtin.lossy_to[u32](zero_i) == 0)
    assert(builtin.lossy_to[u32](u32_max_i) == 4294967295)
    assert(builtin.lossy_to[u32](u32_over_i) == 0)
    assert(C_I64_TO_U32_OVER_LOSSY == 0)
    assert(builtin.truncate[u32](u32_over_i) == 0)
    assert(builtin.narrow[u32](u32_max_i) == 4294967295)
    assert(C_I64_TO_U32_MAX_NARROW == 4294967295)

    // Method & unqualified forms
    assert(neg1.try_to[u32]().is_none())
    assert((u32_max_i.try_to[u32]() ?? 0) == 4294967295)
    assert(u32_over_i.lossy_to[u32]() == 0)
    assert(u32_max_i.narrow[u32]() == 4294967295)
    assert((try_to[u32](u32_max_i) ?? 0) == 4294967295)
    assert(lossy_to[u32](neg1) == 4294967295)

    // 2. u64 -> i64 boundary matrix (0, i64::MAX, i64::MAX + 1, u64::MAX)
    let u_zero = hide_u64(0 as u64, z)
    let u_imax = hide_u64(9223372036854775807 as u64, z)
    let u_hi = hide_u64(9223372036854775808 as u64, z)
    let u_max = hide_u64(18446744073709551615 as u64, z)

    assert((builtin.try_to[i64](u_zero) ?? -1) == 0)
    assert((C_U64_TO_I64_ZERO_TRY ?? -1) == 0)
    assert((builtin.try_to[i64](u_imax) ?? -1) == 9223372036854775807)
    assert((C_U64_TO_I64_MAX_TRY ?? -1) == 9223372036854775807)
    assert(builtin.try_to[i64](u_hi).is_none())
    assert(C_U64_TO_I64_HI_TRY.is_none())
    assert(builtin.try_to[i64](u_max).is_none())
    assert(C_U64_TO_I64_UMAX_TRY.is_none())

    assert(builtin.lossy_to[i64](u_zero) == 0)
    assert(builtin.lossy_to[i64](u_imax) == 9223372036854775807)
    assert(builtin.lossy_to[i64](u_hi) == -9223372036854775808)
    assert(C_U64_TO_I64_HI_LOSSY == -9223372036854775808)
    assert(builtin.lossy_to[i64](u_max) == -1)
    assert(C_U64_TO_I64_UMAX_LOSSY == -1)
    assert(builtin.narrow[i64](u_imax) == 9223372036854775807)

    // 3. i64/u64 -> f64 precision boundaries (2^53 vs 2^53 + 1, MIN, MAX)
    let p53_i = hide_i64(9007199254740992, z)
    let p53p1_i = hide_i64(9007199254740993, z)
    let n53_i = hide_i64(-9007199254740992, z)
    let n53p1_i = hide_i64(-9007199254740993, z)
    let i64_max = hide_i64(9223372036854775807, z)
    let i64_min = hide_i64(-9223372036854775808, z)
    let p53_u = hide_u64(9007199254740992 as u64, z)
    let p53p1_u = hide_u64(9007199254740993 as u64, z)

    assert((builtin.try_to[f64](p53_i) ?? 0.0) == 9007199254740992.0)
    assert((C_I64_2P53_TRY ?? 0.0) == 9007199254740992.0)
    assert(C_FN_2P53_OK)
    assert(builtin.try_to[f64](p53p1_i).is_none())
    assert(C_I64_2P53P1_TRY.is_none())
    assert(!C_FN_2P53P1_OK)
    assert(builtin.lossy_to[f64](p53p1_i) == 9007199254740992.0)
    assert(C_I64_2P53P1_LOSSY == 9007199254740992.0)

    assert((builtin.try_to[f64](n53_i) ?? 0.0) == -9007199254740992.0)
    assert(builtin.try_to[f64](n53p1_i).is_none())
    assert(builtin.try_to[f64](i64_max).is_none())
    assert(C_I64_MAX_TRY_F64.is_none())
    assert(builtin.try_to[f64](i64_min).is_some())
    assert((builtin.try_to[f64](p53_u) ?? 0.0) == 9007199254740992.0)
    assert((C_U64_2P53_TRY ?? 0.0) == 9007199254740992.0)
    assert(builtin.try_to[f64](p53p1_u).is_none())
    assert(C_U64_2P53P1_TRY.is_none())
    assert(builtin.try_to[f64](u_max).is_none())
    assert(C_U64_MAX_TRY_F64.is_none())
    assert(builtin.narrow[f64](p53_i) == 9007199254740992.0)

    // i32/u32 -> f32 precision boundaries (2^24 vs 2^24 + 1)
    let p24_i = hide_i32(16777216 as i32, z)
    let p24p1_i = hide_i32(16777217 as i32, z)
    let p24_u = hide_u32(16777216 as u32, z)
    let p24p1_u = hide_u32(16777217 as u32, z)
    assert((builtin.try_to[f32](p24_i) ?? (0.0 as f32)) == (16777216.0 as f32))
    assert(builtin.try_to[f32](p24p1_i).is_none())
    assert((builtin.try_to[f32](p24_u) ?? (0.0 as f32)) == (16777216.0 as f32))
    assert(builtin.try_to[f32](p24p1_u).is_none())

    // 4. Float -> Int boundaries (1.5, -1.5, -0.5, -0.0, +0.0, NaN, +inf, -inf, OOR)
    let f_pos_frac = hide_f64(1.5, z)
    let f_neg_frac = hide_f64(-1.5, z)
    let f_neg_half = hide_f64(-0.5, z)
    let f_neg_zero = hide_f64(-0.0, z)
    let f_pos_zero = hide_f64(0.0, z)
    let f_nan = hide_f64(0.0 / 0.0, z)
    let f_pinf = hide_f64(1.0 / 0.0, z)
    let f_ninf = hide_f64(-1.0 / 0.0, z)
    let f_256 = hide_f64(256.0, z)
    let f_neg1 = hide_f64(-1.0, z)
    let f_128 = hide_f64(128.0, z)
    let f_neg129 = hide_f64(-129.0, z)
    let f_neg128_9 = hide_f64(-128.9, z)
    let f_255_9 = hide_f64(255.9, z)
    let f_2p63 = hide_f64(builtin.bitcast[f64](0x43e0000000000000 as u64), z)
    let f_2p64 = hide_f64(builtin.bitcast[f64](0x43f0000000000000 as u64), z)
    let f_n2p63 = hide_f64(builtin.bitcast[f64](0xc3e0000000000000 as u64), z)
    let f_u32_max = hide_f64(4294967295.0, z)
    let f_u32_over = hide_f64(4294967296.0, z)

    assert(builtin.try_to[i64](f_pos_frac).is_none())
    assert(C_F64_POS_FRAC_TRY.is_none())
    assert(C_FN_F64_FRAC == 99)
    assert(builtin.try_to[i64](f_neg_frac).is_none())
    assert(C_F64_NEG_FRAC_TRY.is_none())
    assert(builtin.try_to[u32](f_neg_half).is_none())
    assert((builtin.try_to[i64](f_neg_zero) ?? 99) == 0)
    assert((C_F64_NEG_ZERO_I64_TRY ?? 99) == 0)
    assert(C_FN_F64_EXACT == 0)
    assert((builtin.try_to[u32](f_neg_zero) ?? 99) == 0)
    assert((C_F64_NEG_ZERO_U32_TRY ?? 99) == 0)
    assert((builtin.try_to[i64](f_pos_zero) ?? 99) == 0)
    assert((builtin.try_to[u64](f_pos_zero) ?? 99) == 0)

    assert(builtin.try_to[i64](f_nan).is_none())
    assert(C_F64_NAN_TRY.is_none())
    assert(C_FN_F64_NAN == 99)
    assert(builtin.try_to[u64](f_nan).is_none())
    assert(builtin.try_to[i64](f_pinf).is_none())
    assert(C_F64_PINF_TRY.is_none())
    assert(builtin.try_to[u64](f_pinf).is_none())
    assert(builtin.try_to[i64](f_ninf).is_none())
    assert(C_F64_NINF_TRY.is_none())
    assert(builtin.try_to[u64](f_ninf).is_none())

    assert(builtin.try_to[u8](f_256).is_none())
    assert(C_F64_OOR_U8_TRY.is_none())
    assert(builtin.try_to[u8](f_neg1).is_none())
    assert(builtin.try_to[i8](f_128).is_none())
    assert(builtin.try_to[i8](f_neg129).is_none())
    assert((builtin.try_to[u32](f_u32_max) ?? 0) == 4294967295)
    assert(builtin.try_to[u32](f_u32_over).is_none())
    assert(builtin.try_to[i64](f_2p63).is_none())
    assert(builtin.try_to[u64](f_2p64).is_none())
    assert((builtin.try_to[i64](f_n2p63) ?? 0) == -9223372036854775808)

    // lossy_to float -> int truncates toward zero within truncated range
    assert(builtin.lossy_to[i64](f_pos_frac) == 1)
    assert(C_F64_POS_FRAC_LOSSY == 1)
    assert(builtin.lossy_to[i64](f_neg_frac) == -1)
    assert(C_F64_NEG_FRAC_LOSSY == -1)
    assert(builtin.lossy_to[u32](f_neg_half) == 0)
    assert(C_F64_NEG_HALF_U32_LOSSY == 0)
    assert(builtin.lossy_to[i8](f_neg128_9) == -128)
    assert(C_F64_NEG128_9_I8_LOSSY == -128)
    assert(builtin.lossy_to[u8](f_255_9) == 255)
    assert(builtin.lossy_to[u32](f_neg_zero) == 0)
    assert(builtin.lossy_to[i64](f_neg_zero) == 0)

    // f32 -> int boundaries
    let f32_nan = hide_f32((0.0 as f32) / (0.0 as f32), z)
    let f32_inf = hide_f32((1.0 as f32) / (0.0 as f32), z)
    let f32_frac = hide_f32(1.5 as f32, z)
    let f32_neg_half = hide_f32(-0.5 as f32, z)
    assert(builtin.try_to[i32](f32_nan).is_none())
    assert(builtin.try_to[u32](f32_inf).is_none())
    assert(builtin.try_to[i32](f32_frac).is_none())
    assert(builtin.lossy_to[i32](f32_frac) == 1)
    assert(builtin.lossy_to[u32](f32_neg_half) == 0)

    // 5. Float -> Float narrowing (f64 -> f32)
    assert((builtin.try_to[f32](f_pos_frac) ?? (0.0 as f32)) == (1.5 as f32))
    assert(builtin.try_to[f32](hide_f64(0.1, z)).is_none())
    assert(builtin.try_to[f32](f_pinf).is_some())
    assert(builtin.try_to[f32](f_ninf).is_some())
    assert(builtin.try_to[f32](f_nan).is_some())
    assert(builtin.try_to[f32](hide_f64(1e300, z)).is_none())

    // 6. Single-evaluation proof across all conversion forms and branches
    let mut ctr = Counter { calls: 0 }
    let w = builtin.to[i64](ctr.next_u8(7 as u8))
    assert(w == 7 && ctr.calls == 1)

    let t1 = builtin.try_to[u32](ctr.next_i64(42))
    assert((t1 ?? 0) == 42 && ctr.calls == 2)
    let t2 = builtin.try_to[u32](ctr.next_i64(-1))
    assert(t2.is_none() && ctr.calls == 3)

    let t3 = builtin.try_to[f64](ctr.next_i64(9007199254740992))
    assert(t3.is_some() && ctr.calls == 4)
    let t4 = builtin.try_to[f64](ctr.next_i64(9007199254740993))
    assert(t4.is_none() && ctr.calls == 5)
    let t5 = builtin.try_to[f64](ctr.next_u64(18446744073709551615 as u64))
    assert(t5.is_none() && ctr.calls == 6)

    let t6 = builtin.try_to[i64](ctr.next_f64(42.0))
    assert((t6 ?? 0) == 42 && ctr.calls == 7)
    let t7 = builtin.try_to[i64](ctr.next_f64(1.5))
    assert(t7.is_none() && ctr.calls == 8)
    let t8 = builtin.try_to[u32](ctr.next_f64(f_nan))
    assert(t8.is_none() && ctr.calls == 9)

    let t9 = builtin.try_to[f32](ctr.next_f64(1.5))
    assert(t9.is_some() && ctr.calls == 10)
    let t10 = builtin.try_to[f32](ctr.next_f64(0.1))
    assert(t10.is_none() && ctr.calls == 11)

    let n1 = builtin.narrow[u32](ctr.next_i64(123))
    assert(n1 == 123 && ctr.calls == 12)
    let n2 = builtin.narrow[f64](ctr.next_i64(9007199254740992))
    assert(n2 == 9007199254740992.0 && ctr.calls == 13)
    let n3 = builtin.narrow[i64](ctr.next_f64(-42.0))
    assert(n3 == -42 && ctr.calls == 14)

    let l1 = builtin.lossy_to[u32](ctr.next_i64(-1))
    assert(l1 == 4294967295 && ctr.calls == 15)
    let l2 = builtin.lossy_to[i64](ctr.next_f64(-1.5))
    assert(l2 == -1 && ctr.calls == 16)
    let l3 = builtin.lossy_to[u32](ctr.next_f64(-0.5))
    assert(l3 == 0 && ctr.calls == 17)
    let l4 = builtin.truncate[u8](ctr.next_i64(300))
    assert(l4 == 44 && ctr.calls == 18)

    let m1 = ctr.next_i64(55).try_to[u32]()
    assert((m1 ?? 0) == 55 && ctr.calls == 19)
    let m2 = ctr.next_f64(2.75).lossy_to[u32]()
    assert(m2 == 2 && ctr.calls == 20)

    return 0
}
"""

TRAP_MATRIX_PROGRAM = """\
extern "C" fn getchar() -> i32

fn main() -> i64 {
    let case_id = unsafe { getchar() }
    let z = builtin.to[i64](unsafe { getchar() })
    let uz = builtin.lossy_to[u64](z)
    let f_nan = builtin.bitcast[f64](builtin.bitcast[u64](0.0 / 0.0) ^ uz)
    let f_pinf = builtin.bitcast[f64](builtin.bitcast[u64](1.0 / 0.0) ^ uz)
    let f_ninf = builtin.bitcast[f64](builtin.bitcast[u64](-1.0 / 0.0) ^ uz)
    let f_neg1 = builtin.bitcast[f64](builtin.bitcast[u64](-1.0) ^ uz)
    let f_256 = builtin.bitcast[f64](builtin.bitcast[u64](256.0) ^ uz)
    let f_neg129 = builtin.bitcast[f64](builtin.bitcast[u64](-129.0) ^ uz)
    let f_2p63 = builtin.bitcast[f64]((0x43e0000000000000 as u64) ^ uz)
    let f_2p64 = builtin.bitcast[f64]((0x43f0000000000000 as u64) ^ uz)

    if case_id == 1 { return builtin.lossy_to[i64](f_nan) }
    if case_id == 2 { return builtin.lossy_to[i64](f_pinf) }
    if case_id == 3 { return builtin.lossy_to[i64](f_ninf) }
    if case_id == 4 { return builtin.to[i64](builtin.lossy_to[u32](f_neg1)) }
    if case_id == 5 { return builtin.to[i64](builtin.lossy_to[u8](f_256)) }
    if case_id == 6 { return builtin.to[i64](builtin.lossy_to[i8](f_neg129)) }
    if case_id == 7 { return builtin.lossy_to[i64](f_2p63) }
    if case_id == 8 { return builtin.lossy_to[i64](builtin.lossy_to[u64](f_2p64)) }
    if case_id == 9 { return builtin.to[i64](builtin.narrow[u32](-1 ^ z)) }
    if case_id == 10 { return builtin.narrow[i64](builtin.bitcast[f64](builtin.bitcast[u64](1.5) ^ uz)) }
    if case_id == 11 {
        let f = builtin.narrow[f64](9007199254740993 ^ z)
        return builtin.lossy_to[i64](f)
    }
    if case_id == 12 { return f_pinf as i64 }
    return 0
}
"""

IR_GUARD_PROGRAM = """\
pub fn ir_try_f64_i64(x: f64) -> Option[i64] { return builtin.try_to[i64](x) }
pub fn ir_try_f64_u64(x: f64) -> Option[u64] { return builtin.try_to[u64](x) }
pub fn ir_lossy_f64_i64(x: f64) -> i64 { return builtin.lossy_to[i64](x) }
pub fn ir_lossy_f64_u32(x: f64) -> u32 { return builtin.lossy_to[u32](x) }
pub fn ir_narrow_f64_i32(x: f64) -> i32 { return builtin.narrow[i32](x) }
pub fn ir_cast_f64_i64(x: f64) -> i64 { return x as i64 }
pub fn ir_try_i64_f64(x: i64) -> Option[f64] { return builtin.try_to[f64](x) }
pub fn ir_try_u64_f64(x: u64) -> Option[f64] { return builtin.try_to[f64](x) }

fn main() {}
"""


class NumericConversionsKov2036Tests(unittest.TestCase):
    def _env(self, tmp_dir: Path) -> dict[str, str]:
        env = os.environ.copy()
        env["KOVA_FRONTEND_CACHE"] = "0"
        env["KOVA_CGU_CACHE"] = "0"
        env["KOVA_NO_CACHE"] = "1"
        env["KOVA_GLOBAL_CACHE_DIR"] = str(tmp_dir / "cache")
        return env

    def _check(self, source: str, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="kova_kov2036_chk_") as td:
            tmp_dir = Path(td)
            src = tmp_dir / "case.kova"
            src.write_text(source, encoding="utf-8")
            cmd = [str(KOVA), "check", str(src)]
            if extra_args:
                cmd.extend(extra_args)
            return subprocess.run(
                cmd,
                env=self._env(tmp_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )

    def test_lossless_to_rejects_non_lossless_conversions(self) -> None:
        cases = [
            ("i64_to_u32", "fn f(x: i64) -> u32 { return builtin.to[u32](x) }\nfn main() {}"),
            ("u64_to_i64", "fn f(x: u64) -> i64 { return builtin.to[i64](x) }\nfn main() {}"),
            ("i8_to_u16", "fn f(x: i8) -> u16 { return builtin.to[u16](x) }\nfn main() {}"),
            ("u8_to_i8", "fn f(x: u8) -> i8 { return builtin.to[i8](x) }\nfn main() {}"),
            ("i32_to_u32", "fn f(x: i32) -> u32 { return builtin.to[u32](x) }\nfn main() {}"),
            ("u32_to_i32", "fn f(x: u32) -> i32 { return builtin.to[i32](x) }\nfn main() {}"),
            ("i64_to_f64", "fn f(x: i64) -> f64 { return builtin.to[f64](x) }\nfn main() {}"),
            ("u64_to_f64", "fn f(x: u64) -> f64 { return builtin.to[f64](x) }\nfn main() {}"),
            ("i32_to_f32", "fn f(x: i32) -> f32 { return builtin.to[f32](x) }\nfn main() {}"),
            ("u32_to_f32", "fn f(x: u32) -> f32 { return builtin.to[f32](x) }\nfn main() {}"),
            ("f64_to_f32", "fn f(x: f64) -> f32 { return builtin.to[f32](x) }\nfn main() {}"),
            ("f64_to_i64", "fn f(x: f64) -> i64 { return builtin.to[i64](x) }\nfn main() {}"),
            ("f32_to_u32", "fn f(x: f32) -> u32 { return builtin.to[u32](x) }\nfn main() {}"),
            ("method_i64_to_u32", "fn f(x: i64) -> u32 { return x.to[u32]() }\nfn main() {}"),
            ("unqualified_u64_to_f64", "fn f(x: u64) -> f64 { return to[f64](x) }\nfn main() {}"),
            ("generic_mono_i64_to_u32", "fn bad[T](x: T) -> u32 { return builtin.to[u32](x) }\nfn main() { let _ = bad[i64](1) }"),
            ("ptr_to_u64", "fn f(p: *const u8) -> u64 { return builtin.to[u64](p) }\nfn main() {}"),
            ("ptr_try_to_u64", "fn f(p: *const u8) -> Option[u64] { return builtin.try_to[u64](p) }\nfn main() {}"),
        ]
        for label, src in cases:
            with self.subTest(case=label):
                res = self._check(src)
                out = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed:\n{out}")
                self.assertIn("E0202", out, f"{label} missing E0202:\n{out}")

    def test_lossless_to_accepts_strictly_lossless_widening(self) -> None:
        src = """\
fn f(
    a: i8, b: u8, c: i16, d: u16, e: i32, u: u32, i: i64, uu: u64,
    f32v: f32, f64v: f64, fl: bool, ch: char, us: usize, isz: isize
) {
    let _1: i16 = builtin.to[i16](a)
    let _2: i32 = builtin.to[i32](c)
    let _3: i64 = builtin.to[i64](e)
    let _4: i128 = builtin.to[i128](i)
    let _5: u16 = builtin.to[u16](b)
    let _6: u32 = builtin.to[u32](d)
    let _7: u64 = builtin.to[u64](u)
    let _8: u128 = builtin.to[u128](uu)
    let _9: i16 = builtin.to[i16](b)
    let _10: i32 = builtin.to[i32](d)
    let _11: i64 = builtin.to[i64](u)
    let _12: i128 = builtin.to[i128](uu)
    let _13: f32 = builtin.to[f32](c)
    let _14: f32 = builtin.to[f32](d)
    let _15: f64 = builtin.to[f64](e)
    let _16: f64 = builtin.to[f64](u)
    let _17: f64 = builtin.to[f64](f32v)
    let _18: i64 = builtin.to[i64](i)
    let _19: f64 = builtin.to[f64](f64v)
    let _20: i64 = builtin.to[i64](fl)
    let _21: u32 = builtin.to[u32](ch)
    let _22: char = builtin.to[char](b)
    let _23: usize = builtin.to[usize](us)
    let _24: isize = builtin.to[isize](isz)
    let _25: i64 = u.to[i64]()
    let _26: f64 = to[f64](f32v)
}
fn main() {}
"""
        res = self._check(src)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_usize_isize_target_width_portability(self) -> None:
        ok_32 = """\
fn f(u32v: u32, i32v: i32, u16v: u16, us: usize, isz: isize) {
    let _1: usize = builtin.to[usize](u32v)
    let _2: u32 = builtin.to[u32](us)
    let _3: isize = builtin.to[isize](i32v)
    let _4: i32 = builtin.to[i32](isz)
    let _5: u64 = builtin.to[u64](us)
    let _6: i64 = builtin.to[i64](us)
    let _7: f64 = builtin.to[f64](us)
    let _8: i64 = builtin.to[i64](isz)
    let _9: f64 = builtin.to[f64](isz)
    let _10: isize = builtin.to[isize](u16v)
}
fn main() {}
"""
        bad_32 = [
            ("u64_to_usize_32", "fn f(x: u64) -> usize { return builtin.to[usize](x) }\nfn main() {}"),
            ("i64_to_isize_32", "fn f(x: i64) -> isize { return builtin.to[isize](x) }\nfn main() {}"),
            ("i64_to_usize_32", "fn f(x: i64) -> usize { return builtin.to[usize](x) }\nfn main() {}"),
            ("u32_to_isize_32", "fn f(x: u32) -> isize { return builtin.to[isize](x) }\nfn main() {}"),
            ("usize_to_isize_32", "fn f(x: usize) -> isize { return builtin.to[isize](x) }\nfn main() {}"),
            ("usize_to_f32_32", "fn f(x: usize) -> f32 { return builtin.to[f32](x) }\nfn main() {}"),
            ("const_u64_to_usize_32", "const BAD: usize = builtin.to[usize](1 as u64)\nfn main() {}"),
        ]
        for triple in ("wasm32-unknown-unknown", "i686-unknown-linux-gnu"):
            with self.subTest(target=triple, kind="ok_32"):
                res = self._check(ok_32, [f"--target={triple}"])
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            for label, src in bad_32:
                with self.subTest(target=triple, case=label):
                    res = self._check(src, [f"--target={triple}"])
                    out = res.stdout + res.stderr
                    self.assertNotEqual(res.returncode, 0, f"{triple}/{label} passed:\n{out}")
                    self.assertIn("E0202", out, out)

        ok_64 = """\
const OK_USIZE: usize = builtin.to[usize](1 as u64)
fn f(u32v: u32, u64v: u64, i32v: i32, i64v: i64, us: usize, isz: isize) {
    let _1: usize = builtin.to[usize](u32v)
    let _2: usize = builtin.to[usize](u64v)
    let _3: u64 = builtin.to[u64](us)
    let _4: isize = builtin.to[isize](i32v)
    let _5: isize = builtin.to[isize](i64v)
    let _6: i64 = builtin.to[i64](isz)
    let _7: isize = builtin.to[isize](u32v)
    let _8 = OK_USIZE
}
fn main() {}
"""
        bad_64 = [
            ("usize_to_u32_64", "fn f(x: usize) -> u32 { return builtin.to[u32](x) }\nfn main() {}"),
            ("isize_to_i32_64", "fn f(x: isize) -> i32 { return builtin.to[i32](x) }\nfn main() {}"),
            ("usize_to_i64_64", "fn f(x: usize) -> i64 { return builtin.to[i64](x) }\nfn main() {}"),
            ("usize_to_f64_64", "fn f(x: usize) -> f64 { return builtin.to[f64](x) }\nfn main() {}"),
            ("isize_to_f64_64", "fn f(x: isize) -> f64 { return builtin.to[f64](x) }\nfn main() {}"),
            ("i64_to_usize_64", "fn f(x: i64) -> usize { return builtin.to[usize](x) }\nfn main() {}"),
            ("u64_to_isize_64", "fn f(x: u64) -> isize { return builtin.to[isize](x) }\nfn main() {}"),
            ("usize_to_isize_64", "fn f(x: usize) -> isize { return builtin.to[isize](x) }\nfn main() {}"),
        ]
        res64 = self._check(ok_64, ["--target=x86_64-unknown-linux-gnu"])
        self.assertEqual(res64.returncode, 0, res64.stdout + res64.stderr)
        for label, src in bad_64:
            with self.subTest(target="x86_64-unknown-linux-gnu", case=label):
                res = self._check(src, ["--target=x86_64-unknown-linux-gnu"])
                out = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, f"64/{label} passed:\n{out}")
                self.assertIn("E0202", out, out)

    def test_const_eval_invalid_conversions_rejected(self) -> None:
        cases = [
            ("const_to_neg1_u32", "const BAD: u32 = builtin.to[u32](-1)\nfn main() {}"),
            ("const_to_2p53p1_f64", "const BAD: f64 = builtin.to[f64](9007199254740993)\nfn main() {}"),
            ("const_narrow_neg1_u32", "const BAD: u32 = builtin.narrow[u32](-1)\nfn main() {}"),
            ("const_narrow_over_u32", "const BAD: u32 = builtin.narrow[u32](4294967296)\nfn main() {}"),
            ("const_narrow_frac_i64", "const BAD: i64 = builtin.narrow[i64](1.5)\nfn main() {}"),
            ("const_narrow_2p53p1_f64", "const BAD: f64 = builtin.narrow[f64](9007199254740993)\nfn main() {}"),
            ("const_lossy_nan_i64", "const BAD: i64 = builtin.lossy_to[i64](0.0 / 0.0)\nfn main() {}"),
            ("const_lossy_pinf_i64", "const BAD: i64 = builtin.lossy_to[i64](1.0 / 0.0)\nfn main() {}"),
            ("const_lossy_ninf_i64", "const BAD: i64 = builtin.lossy_to[i64](-1.0 / 0.0)\nfn main() {}"),
            ("const_lossy_neg1_u32", "const BAD: u32 = builtin.lossy_to[u32](-1.0)\nfn main() {}"),
            ("const_lossy_256_u8", "const BAD: u8 = builtin.lossy_to[u8](256.0)\nfn main() {}"),
            ("const_lossy_neg129_i8", "const BAD: i8 = builtin.lossy_to[i8](-129.0)\nfn main() {}"),
            ("const_lossy_neg1_u128", "const BAD: u128 = builtin.lossy_to[u128](-1.0)\nfn main() {}"),
            ("const_lossy_nan_u128", "const BAD: u128 = builtin.lossy_to[u128](0.0 / 0.0)\nfn main() {}"),
            ("const_lossy_pinf_u128", "const BAD: u128 = builtin.lossy_to[u128](1.0 / 0.0)\nfn main() {}"),
            ("const_lossy_2p128_u128", "const BAD: u128 = builtin.lossy_to[u128](builtin.bitcast[f64](0x47f0000000000000 as u64))\nfn main() {}"),
            ("const_lossy_2p127_i128", "const BAD: i128 = builtin.lossy_to[i128](builtin.bitcast[f64](0x47e0000000000000 as u64))\nfn main() {}"),
            ("const_narrow_frac_i128", "const BAD: i128 = builtin.narrow[i128](1.5)\nfn main() {}"),
            ("const_narrow_neg_half_u128", "const BAD: u128 = builtin.narrow[u128](-0.5)\nfn main() {}"),
            ("const_narrow_neg1_u128_float", "const BAD: u128 = builtin.narrow[u128](-1.0)\nfn main() {}"),
            ("const_narrow_nan_i128", "const BAD: i128 = builtin.narrow[i128](0.0 / 0.0)\nfn main() {}"),
            ("const_fn_narrow_neg1_u128", "const fn bad_u128(x: i64) -> u128 { return builtin.narrow[u128](x) }\nconst BAD: u128 = bad_u128(-1)\nfn main() {}"),
            ("shadowed_builtin_narrow_still_checked", "fn narrow[T](x: i64) -> i64 { return 12 }\nconst BAD: u8 = builtin.narrow[u8](256)\nfn main() {}"),
        ]
        for label, src in cases:
            with self.subTest(case=label):
                res = self._check(src)
                out = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed:\n{out}")
                self.assertIn("E0202", out, f"{label} missing E0202:\n{out}")

    def test_128bit_const_float_and_shadowed_conv_names(self) -> None:
        src = """\
fn narrow[T](x: i64) -> i64 { return 12 }
const SHADOW_BEFORE: i64 = narrow[u8](256)
const SHADOW_AFTER: i64 = to[u8](256)
const fn to[T](x: i64) -> i64 { return x + 1 }

const OK_U128_NEG_HALF: u128 = builtin.lossy_to[u128](-0.5)
const OK_I128_TRUNC: i128 = builtin.lossy_to[i128](-1.5)
const OK_I128_EXACT: i128 = builtin.narrow[i128](42.0)
const OK_U128_NEG_ZERO: u128 = builtin.narrow[u128](-0.0)
const OK_TRY_U128_NEG1_NONE: bool = builtin.try_to[u128](-1.0).is_none()
const OK_TRY_I128_FRAC_NONE: bool = builtin.try_to[i128](1.5).is_none()
const fn ct_widen_u128(x: u64) -> u128 { return builtin.to[u128](x) }
const OK_WIDEN_U128: u128 = ct_widen_u128(99 as u64)

fn main() -> i64 {
    assert(SHADOW_BEFORE == 12)
    assert(SHADOW_AFTER == 257)
    assert(OK_U128_NEG_HALF == (0 as u128))
    assert(OK_I128_TRUNC == (-1 as i128))
    assert(OK_I128_EXACT == (42 as i128))
    assert(OK_U128_NEG_ZERO == (0 as u128))
    assert(OK_TRY_U128_NEG1_NONE)
    assert(OK_TRY_I128_FRAC_NONE)
    assert(OK_WIDEN_U128 == (99 as u128))
    return 0
}
"""
        for opt in (0, 2):
            with self.subTest(opt=opt):
                with tempfile.TemporaryDirectory(prefix=f"kova_kov2036_p2_o{opt}_") as td:
                    tmp_dir = Path(td)
                    path = tmp_dir / "p2.kova"
                    path.write_text(src, encoding="utf-8")
                    exe = tmp_dir / f"p2{EXE}"
                    build = subprocess.run(
                        [str(KOVA), "build", str(path), f"--opt={opt}", "--verify-llvm", "-o", str(exe)],
                        env=self._env(tmp_dir),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                    )
                    self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
                    run = subprocess.run([str(exe)], capture_output=True, timeout=30)
                    self.assertEqual(
                        run.returncode,
                        0,
                        f"opt={opt} failed rc={run.returncode}:\n{run.stdout.decode(errors='replace')}\n{run.stderr.decode(errors='replace')}",
                    )

    def test_runtime_boundary_matrix_and_const_parity(self) -> None:
        for opt in (0, 2):
            with self.subTest(opt=opt):
                with tempfile.TemporaryDirectory(prefix=f"kova_kov2036_rt_o{opt}_") as td:
                    tmp_dir = Path(td)
                    src = tmp_dir / "matrix.kova"
                    src.write_text(RUNTIME_MATRIX_PROGRAM, encoding="utf-8")
                    exe = tmp_dir / f"matrix{EXE}"
                    build = subprocess.run(
                        [str(KOVA), "build", str(src), f"--opt={opt}", "--verify-llvm", "-o", str(exe)],
                        env=self._env(tmp_dir),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                    )
                    self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
                    run = subprocess.run(
                        [str(exe)],
                        input=b"\x00",
                        capture_output=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        run.returncode,
                        0,
                        f"opt={opt} failed rc={run.returncode}:\n{run.stdout.decode(errors='replace')}\n{run.stderr.decode(errors='replace')}",
                    )

    def test_runtime_traps_on_invalid_lossy_float_to_int_and_narrow(self) -> None:
        trap_cases = [
            (1, "lossy_nan_i64", "float-to-integer conversion out of range or non-finite"),
            (2, "lossy_pinf_i64", "float-to-integer conversion out of range or non-finite"),
            (3, "lossy_ninf_i64", "float-to-integer conversion out of range or non-finite"),
            (4, "lossy_neg1_u32", "float-to-integer conversion out of range or non-finite"),
            (5, "lossy_256_u8", "float-to-integer conversion out of range or non-finite"),
            (6, "lossy_neg129_i8", "float-to-integer conversion out of range or non-finite"),
            (7, "lossy_2p63_i64", "float-to-integer conversion out of range or non-finite"),
            (8, "lossy_2p64_u64", "float-to-integer conversion out of range or non-finite"),
            (9, "narrow_neg1_u32", "numeric narrow out of range"),
            (10, "narrow_frac_i64", "numeric narrow out of range"),
            (11, "narrow_2p53p1_f64", "numeric narrow out of range"),
            (12, "as_pinf_i64", "float-to-integer conversion out of range or non-finite"),
        ]
        for opt in (0, 2):
            with tempfile.TemporaryDirectory(prefix=f"kova_kov2036_trap_o{opt}_") as td:
                tmp_dir = Path(td)
                src = tmp_dir / "traps.kova"
                src.write_text(TRAP_MATRIX_PROGRAM, encoding="utf-8")
                exe = tmp_dir / f"traps{EXE}"
                build = subprocess.run(
                    [str(KOVA), "build", str(src), f"--opt={opt}", "--verify-llvm", "-o", str(exe)],
                    env=self._env(tmp_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                )
                self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
                for cid, label, expected_msg in trap_cases:
                    with self.subTest(opt=opt, case=label):
                        run = subprocess.run(
                            [str(exe)],
                            input=bytes([cid, 0]),
                            capture_output=True,
                            timeout=15,
                        )
                        combined = (run.stdout + run.stderr).decode("utf-8", errors="replace")
                        self.assertNotEqual(run.returncode, 0, f"opt={opt} {label} did not trap:\n{combined}")
                        self.assertIn(expected_msg, combined, f"opt={opt} {label} wrong trap msg:\n{combined}")

    def test_llvm_ir_guards_every_fptosi_and_fptoui(self) -> None:
        res = self._check(IR_GUARD_PROGRAM, ["--emit-llvm", "--opt=0"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ir = res.stdout
        self.assertIn("define ", ir, "--emit-llvm did not emit LLVM IR")

        guarded_fns = [
            ("ir_try_f64_i64", False),
            ("ir_try_f64_u64", False),
            ("ir_lossy_f64_i64", True),
            ("ir_lossy_f64_u32", True),
            ("ir_narrow_f64_i32", True),
            ("ir_cast_f64_i64", True),
            ("ir_try_i64_f64", False),
            ("ir_try_u64_f64", False),
        ]
        for fn_name, expect_trap in guarded_fns:
            with self.subTest(fn=fn_name):
                fn_ir = _extract_fn_ir(ir, fn_name)
                fp_match = re.search(r"\b(fptosi|fptoui)\b", fn_ir)
                self.assertIsNotNone(fp_match, f"{fn_name} missing expected fptosi/fptoui:\n{fn_ir}")
                before = fn_ir[:fp_match.start()]
                self.assertRegex(before, r"\bfcmp\b", f"{fn_name} missing fcmp guard before {fp_match.group(1)}:\n{fn_ir}")
                self.assertRegex(before, r"\bbr\s+i1\b", f"{fn_name} missing branch guard before {fp_match.group(1)}:\n{fn_ir}")
                if expect_trap:
                    self.assertIn("keel_trap_with_kind", fn_ir, f"{fn_name} missing deterministic trap:\n{fn_ir}")


if __name__ == "__main__":
    unittest.main()
