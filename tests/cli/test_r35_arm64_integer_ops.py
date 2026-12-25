"""Native AArch64 differential tests (LLVM vs --backend=direct-strict) for PR-06:
- Narrow (i8/u8/i16/u16) rotations and 32/64/128-bit rotation regression checks
- Checked unary integer negation (i8/i16/i32/i64/i128) and float FNEG preservation
- Same-width signedness casts (i8<->u8, i16<->u16, i32<->u32) and slice bounds checks
- Direct consumption, LET spill/reload, and high register pressure paths
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest

from test_direct_aarch64_macos_e2e import ROOT, resolve_kova_bin, resolve_rt_lib


IS_NATIVE_AARCH64 = platform.system() in ("Darwin", "Linux") and platform.machine() in (
    "arm64",
    "aarch64",
)

OVERFLOW = ("ArithmeticOverflow", "arithmetic overflow")
BOUNDS = ("BoundsCheck", "slice index out of bounds")


ROTATE_8_SOURCE = """package r35.arm64_rot8

fn rotl_u8(v: u8, n: u8) -> u8 { return v.rotl(n) }
fn rotr_u8(v: u8, n: u8) -> u8 { return v.rotr(n) }
fn rotl_i8(v: i8, n: i8) -> i8 { return v.rotl(n) }
fn rotr_i8(v: i8, n: i8) -> i8 { return v.rotr(n) }

fn pressure_rot8(v: u8, n: u8) -> i64 {
    let a: i64 = builtin.to[i64](v) + 1
    let b: i64 = builtin.to[i64](n) + 2
    let c: i64 = a + b
    let d: i64 = c + 3
    let e: i64 = d + 4
    let f: i64 = e + 5
    let g: i64 = f + 6
    let rl = v.rotl(n)
    let rr = v.rotr(n)
    let sv = builtin.bitcast[i8](v)
    let sn = builtin.bitcast[i8](n)
    let srl = sv.rotl(sn)
    let srr = sv.rotr(sn)
    return (builtin.to[i64](rl) * 3) + (builtin.to[i64](rr) * 5) +
        (builtin.to[i64](srl) * 7) + (builtin.to[i64](srr) * 11) +
        a + b + c + d + e + f + g
}

fn main() {
    let mut hash: i64 = 0
    let mut vi: i64 = 0
    while vi < 256 {
        let vu: u8 = builtin.truncate[u8](vi)
        let vs: i8 = builtin.bitcast[i8](vu)
        let mut ci: i64 = 0
        while ci < 32 {
            let cu: u8 = builtin.truncate[u8](ci)
            let cs: i8 = builtin.bitcast[i8](cu)
            let m: i64 = ci % 8
            let expected_u_l: i64 = if m == 0 { vi } else { ((vi << m) | (vi >> (8 - m))) & 255 }
            let expected_u_r: i64 = if m == 0 { vi } else { ((vi >> m) | (vi << (8 - m))) & 255 }
            let expected_s_l: i8 = builtin.bitcast[i8](builtin.truncate[u8](expected_u_l))
            let expected_s_r: i8 = builtin.bitcast[i8](builtin.truncate[u8](expected_u_r))

            // Direct consumption
            assert(builtin.to[i64](vu.rotl(cu)) == expected_u_l)
            assert(builtin.to[i64](vu.rotr(cu)) == expected_u_r)
            assert(vs.rotl(cs) == expected_s_l)
            assert(vs.rotr(cs) == expected_s_r)

            // LET spill/reload
            let ul: u8 = rotl_u8(vu, cu)
            let ur: u8 = rotr_u8(vu, cu)
            let sl: i8 = rotl_i8(vs, cs)
            let sr: i8 = rotr_i8(vs, cs)
            assert(builtin.to[i64](ul) == expected_u_l)
            assert(builtin.to[i64](ur) == expected_u_r)
            assert(builtin.to[i64](sl) == builtin.to[i64](expected_s_l))
            assert(builtin.to[i64](sr) == builtin.to[i64](expected_s_r))
            assert(builtin.bitcast[u8](sl) == ul)
            assert(builtin.bitcast[u8](sr) == ur)

            hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](ul))
            hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](ur))
            hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](sl))
            hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](sr))
            ci += 1
        }
        vi += 1
    }

    // Signed sign-bit preservation spot checks
    let one_s: i8 = 1
    let min_s: i8 = -128
    let neg1_s: i8 = -1
    assert(one_s.rotr(1) == min_s)
    assert(min_s.rotl(1) == one_s)
    assert(min_s.rotr(1) == 64)
    assert(neg1_s.rotl(3) == neg1_s)
    assert(neg1_s.rotr(7) == neg1_s)

    // High register pressure checks across representative patterns and counts
    let mut p_acc: i64 = 0
    let mut p: i64 = 0
    while p < 32 {
        p_acc = p_acc.wrapping_add(pressure_rot8(0x81, builtin.truncate[u8](p)))
        p_acc = p_acc.wrapping_add(pressure_rot8(0xa5, builtin.truncate[u8](p)))
        p += 1
    }
    print_i64(hash)
    print_i64(p_acc)
}
"""


ROTATE_16_AND_WIDE_SOURCE = """package r35.arm64_rot16

fn rotl_u16(v: u16, n: u16) -> u16 { return v.rotl(n) }
fn rotr_u16(v: u16, n: u16) -> u16 { return v.rotr(n) }
fn rotl_i16(v: i16, n: i16) -> i16 { return v.rotl(n) }
fn rotr_i16(v: i16, n: i16) -> i16 { return v.rotr(n) }

fn pressure_rot16(v: u16, n: u16) -> i64 {
    let a: i64 = builtin.to[i64](v) + 1
    let b: i64 = builtin.to[i64](n) + 2
    let c: i64 = a + b
    let d: i64 = c + 3
    let e: i64 = d + 4
    let f: i64 = e + 5
    let g: i64 = f + 6
    let rl = v.rotl(n)
    let rr = v.rotr(n)
    let sv = builtin.bitcast[i16](v)
    let sn = builtin.bitcast[i16](n)
    let srl = sv.rotl(sn)
    let srr = sv.rotr(sn)
    return (builtin.to[i64](rl) * 3) + (builtin.to[i64](rr) * 5) +
        (builtin.to[i64](srl) * 7) + (builtin.to[i64](srr) * 11) +
        a + b + c + d + e + f + g
}

fn check_u16_value(vi: i64) -> i64 {
    let vu: u16 = builtin.truncate[u16](vi)
    let vs: i16 = builtin.bitcast[i16](vu)
    let mut hash: i64 = 0
    let mut ci: i64 = 0
    while ci < 64 {
        let cu: u16 = builtin.truncate[u16](ci)
        let cs: i16 = builtin.bitcast[i16](cu)
        let m: i64 = ci % 16
        let expected_u_l: i64 = if m == 0 { vi } else { ((vi << m) | (vi >> (16 - m))) & 65535 }
        let expected_u_r: i64 = if m == 0 { vi } else { ((vi >> m) | (vi << (16 - m))) & 65535 }
        let expected_s_l: i16 = builtin.bitcast[i16](builtin.truncate[u16](expected_u_l))
        let expected_s_r: i16 = builtin.bitcast[i16](builtin.truncate[u16](expected_u_r))

        // Direct consumption
        assert(builtin.to[i64](vu.rotl(cu)) == expected_u_l)
        assert(builtin.to[i64](vu.rotr(cu)) == expected_u_r)
        assert(vs.rotl(cs) == expected_s_l)
        assert(vs.rotr(cs) == expected_s_r)

        // LET spill/reload
        let ul: u16 = rotl_u16(vu, cu)
        let ur: u16 = rotr_u16(vu, cu)
        let sl: i16 = rotl_i16(vs, cs)
        let sr: i16 = rotr_i16(vs, cs)
        assert(builtin.to[i64](ul) == expected_u_l)
        assert(builtin.to[i64](ur) == expected_u_r)
        assert(builtin.to[i64](sl) == builtin.to[i64](expected_s_l))
        assert(builtin.to[i64](sr) == builtin.to[i64](expected_s_r))
        assert(builtin.bitcast[u16](sl) == ul)
        assert(builtin.bitcast[u16](sr) == ur)

        hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](ul))
        hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](ur))
        hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](sl))
        hash = hash.wrapping_mul(131).wrapping_add(builtin.to[i64](sr))
        ci += 1
    }
    return hash
}

fn main() {
    let edges: [i64; 14] = [
        0, 1, 2, 127, 128, 255, 256, 21845, 43690, 32767, 32768, 32769, 65534, 65535,
    ]
    let mut total: i64 = 0
    let mut i: i64 = 0
    while i < 14 {
        total = total.wrapping_add(check_u16_value(edges[i]))
        i += 1
    }

    // Fixed-seed deterministic differential values across 0..63
    let mut seed: u64 = 0x9e3779b97f4a7c15
    let mut k: i64 = 0
    while k < 64 {
        seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407)
        let sample: i64 = builtin.to[i64](builtin.truncate[u16](seed >> 32))
        total = total.wrapping_add(check_u16_value(sample))
        k += 1
    }

    // High register pressure checks
    let mut p_acc: i64 = 0
    let mut p: i64 = 0
    while p < 64 {
        p_acc = p_acc.wrapping_add(pressure_rot16(0x8001, builtin.truncate[u16](p)))
        p_acc = p_acc.wrapping_add(pressure_rot16(0xa55a, builtin.truncate[u16](p)))
        p += 1
    }

    // Sanity-check independent 32/64/128-bit rotation paths
    let v32: u32 = 0x12345678
    assert(v32.rotl(8) == 0x34567812)
    assert(v32.rotr(8) == 0x78123456)
    let v64: u64 = 0x0123456789abcdef
    assert(v64.rotl(16) == 0x456789abcdef0123)
    assert(v64.rotr(16) == 0xcdef0123456789ab)
    let one128: u128 = 1
    let v128: u128 = (one128 << 127) | 3
    assert(v128.rotl(1) == 7)
    assert(v128.rotr(1) == ((one128 << 127) | (one128 << 126) | 1))

    print_i64(total)
    print_i64(p_acc)
}
"""


CAST_AND_SLICE_SOURCE = """package r35.arm64_cast_slice

extern "C" fn getchar() -> i32

fn id_i8(v: i8) -> i8 { return v }
fn id_u8(v: u8) -> u8 { return v }
fn id_i16(v: i16) -> i16 { return v }
fn id_u16(v: u16) -> u16 { return v }
fn id_i32(v: i32) -> i32 { return v }
fn id_u32(v: u32) -> u32 { return v }

fn pressure_slice_ok(sl: []u8, neg1: i8) -> i64 {
    let a: i64 = 10
    let b: i64 = 20
    let c: i64 = 30
    let d: i64 = 40
    let e: i64 = 50
    let f: i64 = 60
    let g: i64 = 70
    let elem = sl[builtin.bitcast[u8](neg1)]
    return builtin.to[i64](elem) + a + b + c + d + e + f + g
}

fn pressure_slice_oob(sl: []u8, neg1: i8) -> i64 {
    let a: i64 = 10
    let b: i64 = 20
    let c: i64 = 30
    let d: i64 = 40
    let e: i64 = 50
    let f: i64 = 60
    let g: i64 = 70
    let elem = sl[builtin.bitcast[u8](neg1)]
    return builtin.to[i64](elem) + a + b + c + d + e + f + g
}

fn main() {
    let mode = unsafe { getchar() }

    // Same-width signedness casts: i8 <-> u8, i16 <-> u16, i32 <-> u32
    let i8_m1: i8 = id_i8(-1)
    let i8_min: i8 = id_i8(-128)
    let u8_max: u8 = id_u8(255)
    let u8_mid: u8 = id_u8(128)
    assert(builtin.to[i64](builtin.bitcast[u8](i8_m1)) == 255)
    assert(builtin.to[i64](builtin.bitcast[u8](i8_min)) == 128)
    assert(builtin.to[i64](builtin.bitcast[i8](u8_max)) == -1)
    assert(builtin.to[i64](builtin.bitcast[i8](u8_mid)) == -128)

    let i16_m1: i16 = id_i16(-1)
    let i16_min: i16 = id_i16(-32768)
    let u16_max: u16 = id_u16(65535)
    let u16_mid: u16 = id_u16(32768)
    assert(builtin.to[i64](builtin.bitcast[u16](i16_m1)) == 65535)
    assert(builtin.to[i64](builtin.bitcast[u16](i16_min)) == 32768)
    assert(builtin.to[i64](builtin.bitcast[i16](u16_max)) == -1)
    assert(builtin.to[i64](builtin.bitcast[i16](u16_mid)) == -32768)

    let i32_m1: i32 = id_i32(-1)
    let i32_one: i32 = 1
    let i32_min: i32 = id_i32(i32_one << 31)
    let u32_max: u32 = id_u32(4294967295)
    let u32_mid: u32 = id_u32(2147483648)
    assert(builtin.to[i64](builtin.bitcast[u32](i32_m1)) == 4294967295)
    assert(builtin.to[i64](builtin.bitcast[u32](i32_min)) == 2147483648)
    assert(builtin.to[i64](builtin.bitcast[i32](u32_max)) == -1)
    assert(builtin.to[i64](builtin.bitcast[i32](u32_mid)) == -2147483648)

    // Slice of length 256: direct cast index 255 must succeed
    let mut buf256: [u8; 256] = [0; 256]
    buf256[255] = 77
    let sl256: []u8 = buf256
    // Direct consumption
    let direct_val = sl256[builtin.bitcast[u8](i8_m1)]
    assert(direct_val == 77)
    // LET spill/reload
    let idx_u8: u8 = builtin.bitcast[u8](i8_m1)
    assert(sl256[idx_u8] == 77)
    // High register pressure
    assert(pressure_slice_ok(sl256, i8_m1) == 357)

    // Slice of length 255: same index 255 must trigger out-of-bounds trap
    let buf255: [u8; 255] = [0; 255]
    let sl255: []u8 = buf255
    if mode == 1 {
        let bad = sl255[builtin.bitcast[u8](i8_m1)]
        print_i64(builtin.to[i64](bad))
        return
    }
    if mode == 2 {
        let bad_idx: u8 = builtin.bitcast[u8](i8_m1)
        let bad = sl255[bad_idx]
        print_i64(builtin.to[i64](bad))
        return
    }
    if mode == 3 {
        print_i64(pressure_slice_oob(sl255, i8_m1))
        return
    }

    print_i64(builtin.to[i64](direct_val))
    print_i64(builtin.to[i64](builtin.bitcast[u16](i16_m1)))
    print_i64(builtin.to[i64](builtin.bitcast[u32](i32_m1)))
}
"""


def neg_pressure_program(ty: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Build a checked unary negation test for i8/i16/i32/i64/i128 covering
    direct, LET spill/reload, and high register pressure paths."""
    bits = int(ty[1:])
    min_expr = f"(one << {bits - 1})"
    max_expr = "min_v.wrapping_sub(one)"
    cases = {
        "direct_min": OVERFLOW,
        "let_min": OVERFLOW,
        "pressure_min": OVERFLOW,
    }
    source = f"""package r35.arm64_neg_{ty}

extern "C" fn getchar() -> i32

fn neg_direct(v: {ty}) -> {ty} {{ return -v }}

fn neg_let(v: {ty}) -> {ty} {{
    let r: {ty} = -v
    return r
}}

fn neg_pressure(v: {ty}) -> {ty} {{
    let a: i64 = 1
    let b: i64 = 2
    let c: i64 = 3
    let d: i64 = 4
    let e: i64 = 5
    let f: i64 = 6
    let g: i64 = a + b + c + d + e + f
    let r: {ty} = -v
    assert(g == 21)
    return r
}}

fn main() {{
    let mode = unsafe {{ getchar() }}
    let zero: {ty} = 0
    let one: {ty} = 1
    let neg1: {ty} = -one
    let min_v: {ty} = {min_expr}
    let min_p1: {ty} = min_v + one
    let max_v: {ty} = {max_expr}

    if mode == 1 {{
        let bad: {ty} = -min_v
        assert(bad == zero)
        return
    }}
    if mode == 2 {{
        let bad: {ty} = neg_let(min_v)
        assert(bad == zero)
        return
    }}
    if mode == 3 {{
        let bad: {ty} = neg_pressure(min_v)
        assert(bad == zero)
        return
    }}

    // Valid edge values across direct, LET spill/reload, and high register pressure
    assert(neg_direct(min_p1) == max_v)
    assert(neg_direct(neg1) == one)
    assert(neg_direct(zero) == zero)
    assert(neg_direct(one) == neg1)
    assert(neg_direct(max_v) == min_p1)

    assert(neg_let(min_p1) == max_v)
    assert(neg_let(neg1) == one)
    assert(neg_let(zero) == zero)
    assert(neg_let(one) == neg1)
    assert(neg_let(max_v) == min_p1)

    assert(neg_pressure(min_p1) == max_v)
    assert(neg_pressure(neg1) == one)
    assert(neg_pressure(zero) == zero)
    assert(neg_pressure(one) == neg1)
    assert(neg_pressure(max_v) == min_p1)

    // Preserve float FNEG path
    let f32_v: f32 = 1.5
    let f64_v: f64 = -2.25
    assert(-f32_v == -1.5)
    assert(-f64_v == 2.25)

    print_i64({bits})
}}
"""
    return source, cases


def _make_env(root: Path, backend: str) -> dict[str, str]:
    cache = str(root / f"cache-{backend}")
    env = dict(
        os.environ,
        KEEL_SOURCE_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_DIRECT_TRACE="1",
        KOVA_GLOBAL_CACHE_DIR=cache,
        KEEL_GLOBAL_CACHE_DIR=cache,
        KOVA_LOCAL_CACHE_DIR=str(root / f"local-{backend}"),
        KEEL_LOCAL_CACHE_DIR=str(root / f"local-{backend}"),
    )
    if runtime := resolve_rt_lib():
        env["KEEL_RT_LIB"] = runtime
    return env


@unittest.skipUnless(IS_NATIVE_AARCH64, "requires native AArch64")
class R35Arm64IntegerOpsTests(unittest.TestCase):
    def _build(self, root: Path, name: str, source: str, backend: str) -> tuple[Path, dict[str, str]]:
        src = root / f"{name}.kova"
        src.write_text(source, encoding="utf-8")
        exe = root / f"{name}-{backend}"
        env = _make_env(root, backend)
        build = subprocess.run(
            [str(resolve_kova_bin()), "build", f"--backend={backend}", str(src), "-o", str(exe)],
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(build.returncode, 0, f"{name} ({backend}) build failed:\n{build.stderr}")
        if backend == "direct-strict":
            self.assertIn("backend=direct-aarch64", build.stderr)
        return exe, env

    def _compare_plain(self, name: str, source: str) -> None:
        with tempfile.TemporaryDirectory(prefix=f"r35-{name}-") as td:
            root = Path(td)
            outputs = {}
            for backend in ("llvm", "direct-strict"):
                exe, env = self._build(root, name, source, backend)
                run = subprocess.run([str(exe)], env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(run.returncode, 0, f"{name} ({backend}) failed:\n{run.stderr}")
                outputs[backend] = (run.returncode, run.stdout, run.stderr)
            self.assertEqual(outputs["direct-strict"], outputs["llvm"])

    def _compare_with_traps(
        self, name: str, source: str, cases: dict[str, tuple[str, str]]
    ) -> None:
        with tempfile.TemporaryDirectory(prefix=f"r35-{name}-") as td:
            root = Path(td)
            results = {}
            for backend in ("llvm", "direct-strict"):
                exe, env = self._build(root, name, source, backend)
                for index, expr in enumerate(["valid", *cases]):
                    with self.subTest(name=name, backend=backend, expr=expr):
                        crash = root / "trap"
                        crash.unlink(missing_ok=True)
                        run = subprocess.run(
                            [str(exe)],
                            input=bytes([index]),
                            capture_output=True,
                            env=dict(env, KEEL_CRASH_OUT=str(crash)),
                            timeout=15,
                        )
                        if index:
                            kind, msg = cases[expr]
                            self.assertNotEqual(run.returncode, 0)
                            self.assertIn(msg.encode(), run.stderr)
                            self.assertIn(kind.encode() + b"\0", crash.read_bytes())
                        else:
                            self.assertEqual(run.returncode, 0, run.stderr)
                        actual = (run.returncode, run.stdout, run.stderr)
                        if backend == "llvm":
                            results[expr] = actual
                        else:
                            self.assertEqual(actual, results[expr])

    def test_narrow_rotations_i8_u8(self) -> None:
        self._compare_plain("rot8", ROTATE_8_SOURCE)

    def test_narrow_rotations_i16_u16_and_wide_regression(self) -> None:
        self._compare_plain("rot16", ROTATE_16_AND_WIDE_SOURCE)

    def test_checked_negation_all_widths(self) -> None:
        for ty in ("i8", "i16", "i32", "i64", "i128"):
            with self.subTest(ty=ty):
                source, cases = neg_pressure_program(ty)
                self._compare_with_traps(f"neg_{ty}", source, cases)

    def test_slot_cache_spill_with_checked_intop_and_slice(self) -> None:
        self._compare_plain("slot_cache_spill", SLOT_CACHE_SPILL_PRESSURE_SOURCE)

    def test_same_width_signedness_casts_and_slices(self) -> None:
        cases = {
            "slice255_direct": BOUNDS,
            "slice255_let": BOUNDS,
            "slice255_pressure": BOUNDS,
        }
        self._compare_with_traps("cast_slice", CAST_AND_SLICE_SOURCE, cases)



SLOT_CACHE_SPILL_PRESSURE_SOURCE = """package r35.arm64_slot_cache_spill

fn spill_x2_checked_and_slice(a: i64, b: i64, s: String) -> i64 {
    // Exhaust X9..X13 GP pool with >=5 live 64-bit temps before checked_add/mul + slice index.
    let t0: i64 = a + 11
    let t1: i64 = b + 17
    let t2: i64 = t0 + t1
    let t3: i64 = t2 + 23
    let t4: i64 = t3 + 29
    let t5: i64 = t4 + 31
    let spilled: i64 = (a + b) * 3 + (t0 + t1 + t2 + t3 + t4 + t5)
    // Subsequent checked_add/checked_mul and slice indexing clobber X1..X4 directly.
    let c1: i64 = (a + 7) * (b + 13)
    let idx: i64 = (a & 3)
    let ch: i64 = builtin.to[i64](s[idx])
    return spilled + c1 + ch + t0 + t1 + t2 + t3 + t4 + t5
}

fn main() {
    let s = "abcdefgh"
    let r0 = spill_x2_checked_and_slice(5, 9, s)
    let r1 = spill_x2_checked_and_slice(123, 456, s)
    print_i64(r0)
    print_i64(r1)
}
"""


class R35Arm64SlotCacheCrossCompileTests(unittest.TestCase):
    def test_spill_checked_intop_and_slice_emits_aarch64_obj(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r35-arm64-spill-") as td:
            root = Path(td)
            src = root / "spill.kova"
            obj = root / "spill.o"
            src.write_text(SLOT_CACHE_SPILL_PRESSURE_SOURCE, encoding="utf-8")
            env = _make_env(root, "direct-strict")
            env["KOVA_NO_CACHE"] = "1"
            build = subprocess.run(
                [
                    str(resolve_kova_bin()),
                    "build",
                    "--opt=0",
                    "--emit-obj",
                    "--backend=direct-strict",
                    "--target=aarch64-unknown-linux-gnu",
                    str(src),
                    "-o",
                    str(obj),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=240,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertTrue(obj.is_file() and obj.stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
