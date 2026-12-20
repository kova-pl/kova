"""Verify narrow integer pointer index normalization on direct_aarch64.

Covers:
- Signed narrow indices (i8, i16, i32) sign-extended to 64-bit offsets.
- Unsigned narrow indices (u8, u16, u32) zero-extended to 64-bit offsets.
- Element size == 1 (u8), power-of-two scaled (i64, 8 bytes), and non-power-of-two
  scaled (24-byte struct) pointer loads and stores.
- Three index operand sources: direct register results, immediates, and stack-slot
  reloads (including post-use source preservation and RegAlloc cache consistency).
"""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest

from test_direct_aarch64_macos_e2e import ROOT, resolve_kova_bin, resolve_rt_lib


KOVA_SOURCE = """
extern "C" fn calloc(count: i64, width: i64) -> i64
extern "C" fn free(address: i64) -> void

struct Triple {
    a: i64,
    b: i64,
    c: i64,
}

const IMM_I8_NEG: i8 = -3
const IMM_I16_NEG: i16 = -5
const IMM_I32_NEG: i32 = -7
const IMM_U8_HI: u8 = 200
const IMM_U16_HI: u16 = 32773
const IMM_U32_POS: u32 = 11

fn touch_regs(x: i64) -> i64 {
    return (x * 3) ^ 0x55
}

fn dyn_i8(v: i64) -> i8 {
    return builtin.truncate[i8](v)
}

fn dyn_i16(v: i64) -> i16 {
    return builtin.truncate[i16](v)
}

fn dyn_i32(v: i64) -> i32 {
    return builtin.truncate[i32](v)
}

fn dyn_u8(v: i64) -> u8 {
    return builtin.truncate[u8](v)
}

fn dyn_u16(v: i64) -> u16 {
    return builtin.truncate[u16](v)
}

fn dyn_u32(v: i64) -> u32 {
    return builtin.truncate[u32](v)
}

fn test_u8_elem_size_1() -> i64 {
    // 65536 bytes: enough for negative offsets from mid=256 and u16 high-bit offsets from base=0.
    let buf = unsafe { calloc(65536, 1) }
    assert(buf != 0)
    for i in 0..512 {
        unsafe { ptr_store[u8](buf, i, builtin.truncate[u8]((i * 7 + 3) & 0xff)) }
    }
    unsafe { ptr_store[u8](buf, 32773, 173) }
    unsafe { ptr_store[u8](buf, 32774, 174) }
    unsafe { ptr_store[u8](buf, 32775, 175) }
    let mid = buf + 256

    // 1. Immediate narrow indices (signed negative + unsigned high-bit).
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, IMM_I8_NEG) }), ((253 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, IMM_I16_NEG) }), ((251 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, IMM_I32_NEG) }), ((249 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, IMM_U8_HI) }), ((200 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, IMM_U16_HI) }), 173)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, IMM_U32_POS) }), ((11 * 7 + 3) & 0xff))

    // 2. Direct register results (with dirty upper bits before truncation/wrapping).
    let r_i8: i8 = dyn_i8(0).wrapping_sub(dyn_i8(1))
    let r_i16: i16 = dyn_i16(0).wrapping_sub(dyn_i16(2))
    let r_i32: i32 = dyn_i32(0).wrapping_sub(dyn_i32(4))
    let r_u8: u8 = dyn_u8((-1 << 8) | 255)
    let r_u16: u16 = dyn_u16((-1 << 16) | 32774)
    let r_u32: u32 = dyn_u32((-1 << 32) | 19)

    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, r_i8) }), ((255 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, r_i16) }), ((254 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](mid, r_i32) }), ((252 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, r_u8) }), ((255 * 7 + 3) & 0xff))
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, r_u16) }), 174)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, r_u32) }), ((19 * 7 + 3) & 0xff))

    // Reuse register indices after ptr_load to ensure source values were not overwritten.
    assert_eq(builtin.to[i64](r_i8), -1)
    assert_eq(builtin.to[i64](r_i16), -2)
    assert_eq(builtin.to[i64](r_i32), -4)
    assert_eq(builtin.to[i64](r_u8), 255)
    assert_eq(builtin.to[i64](r_u16), 32774)
    assert_eq(builtin.to[i64](r_u32), 19)

    // 3. Stack-slot reload indices (force spill/cache invalidation across a call).
    let mut s_i8: i8 = dyn_i8(-128)
    let mut s_i16: i16 = dyn_i16(-130)
    let mut s_i32: i32 = dyn_i32(-200)
    let mut s_u8: u8 = dyn_u8(201)
    let mut s_u16: u16 = dyn_u16(32775)
    let mut s_u32: u32 = dyn_u32(23)
    let sink = touch_regs(builtin.to[i64](s_i32))
    assert(sink != 0)

    unsafe { ptr_store[u8](mid, s_i8, 91) }
    unsafe { ptr_store[u8](mid, s_i16, 92) }
    unsafe { ptr_store[u8](mid, s_i32, 93) }
    unsafe { ptr_store[u8](buf, s_u8, 94) }
    unsafe { ptr_store[u8](buf, s_u16, 95) }
    unsafe { ptr_store[u8](buf, s_u32, 96) }

    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 128) }), 91)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 126) }), 92)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 56) }), 93)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 201) }), 94)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 32775) }), 95)
    assert_eq(builtin.to[i64](unsafe { ptr_load[u8](buf, 23) }), 96)

    // Verify slots and base remained intact after stores/loads.
    s_i8 = s_i8 + 1
    assert_eq(builtin.to[i64](s_i8), -127)
    assert_eq(builtin.to[i64](s_i16), -130)
    assert_eq(builtin.to[i64](s_i32), -200)
    assert_eq(builtin.to[i64](s_u8), 201)
    assert_eq(builtin.to[i64](s_u16), 32775)
    assert_eq(builtin.to[i64](s_u32), 23)

    let total = builtin.to[i64](unsafe { ptr_load[u8](buf, 128) }) +
                builtin.to[i64](unsafe { ptr_load[u8](buf, 32775) })
    unsafe { free(buf) }
    return total
}

fn test_i64_pow2_scaled() -> i64 {
    // 65536 i64 elements (512 KiB) for power-of-two scaling (stride = 8).
    let buf = unsafe { calloc(65536, 8) }
    assert(buf != 0)
    for i in 0..512 {
        unsafe { ptr_store[i64](buf, i, i * 1000 + 17) }
    }
    unsafe { ptr_store[i64](buf, 32773, 32773001) }
    unsafe { ptr_store[i64](buf, 32774, 32774002) }
    unsafe { ptr_store[i64](buf, 32775, 32775003) }
    let mid = buf + 256 * 8

    // Immediate indices.
    assert_eq(unsafe { ptr_load[i64](mid, IMM_I8_NEG) }, 253017)
    assert_eq(unsafe { ptr_load[i64](mid, IMM_I16_NEG) }, 251017)
    assert_eq(unsafe { ptr_load[i64](mid, IMM_I32_NEG) }, 249017)
    assert_eq(unsafe { ptr_load[i64](buf, IMM_U8_HI) }, 200017)
    assert_eq(unsafe { ptr_load[i64](buf, IMM_U16_HI) }, 32773001)
    assert_eq(unsafe { ptr_load[i64](buf, IMM_U32_POS) }, 11017)

    // Direct register indices.
    let r_i8: i8 = dyn_i8(0).wrapping_sub(dyn_i8(6))
    let r_i16: i16 = dyn_i16(0).wrapping_sub(dyn_i16(9))
    let r_i32: i32 = dyn_i32(0).wrapping_sub(dyn_i32(12))
    let r_u8: u8 = dyn_u8((-1 << 8) | 250)
    let r_u16: u16 = dyn_u16((-1 << 16) | 32774)
    let r_u32: u32 = dyn_u32((-1 << 32) | 31)

    assert_eq(unsafe { ptr_load[i64](mid, r_i8) }, 250017)
    assert_eq(unsafe { ptr_load[i64](mid, r_i16) }, 247017)
    assert_eq(unsafe { ptr_load[i64](mid, r_i32) }, 244017)
    assert_eq(unsafe { ptr_load[i64](buf, r_u8) }, 250017)
    assert_eq(unsafe { ptr_load[i64](buf, r_u16) }, 32774002)
    assert_eq(unsafe { ptr_load[i64](buf, r_u32) }, 31017)

    // Stack-slot reload indices (with RegAlloc cache flush and store+reload verification).
    let s_i8: i8 = dyn_i8(-12)
    let s_i16: i16 = dyn_i16(-15)
    let s_i32: i32 = dyn_i32(-18)
    let s_u8: u8 = dyn_u8(205)
    let s_u16: u16 = dyn_u16(32775)
    let s_u32: u32 = dyn_u32(42)
    let _ = touch_regs(builtin.to[i64](s_i16))

    unsafe { ptr_store[i64](mid, s_i8, 7001) }
    unsafe { ptr_store[i64](mid, s_i16, 7002) }
    unsafe { ptr_store[i64](mid, s_i32, 7003) }
    unsafe { ptr_store[i64](buf, s_u8, 7004) }
    unsafe { ptr_store[i64](buf, s_u16, 7005) }
    unsafe { ptr_store[i64](buf, s_u32, 7006) }

    assert_eq(unsafe { ptr_load[i64](buf, 244) }, 7001)
    assert_eq(unsafe { ptr_load[i64](buf, 241) }, 7002)
    assert_eq(unsafe { ptr_load[i64](buf, 238) }, 7003)
    assert_eq(unsafe { ptr_load[i64](buf, 205) }, 7004)
    assert_eq(unsafe { ptr_load[i64](buf, 32775) }, 7005)
    assert_eq(unsafe { ptr_load[i64](buf, 42) }, 7006)

    // Verify no double-scaling: adjacent slots remain untouched.
    assert_eq(unsafe { ptr_load[i64](buf, 243) }, 243017)
    assert_eq(unsafe { ptr_load[i64](buf, 245) }, 245017)

    let sum = unsafe { ptr_load[i64](buf, 244) } + unsafe { ptr_load[i64](buf, 32775) }
    unsafe { free(buf) }
    return sum
}

fn test_triple_non_pow2_scaled() -> i64 {
    // 512 elements of 24-byte struct (non-power-of-two multiply path in emit_mul_fold).
    let buf = unsafe { calloc(512, 24) }
    assert(buf != 0)
    for i in 0..512 {
        unsafe { ptr_store[Triple](buf, i, Triple { a: i * 10 + 1, b: i * 10 + 2, c: i * 10 + 3 }) }
    }
    let mid = buf + 256 * 24

    // Immediate indices.
    let t_i8 = unsafe { ptr_load[Triple](mid, IMM_I8_NEG) }
    assert_eq(t_i8.a, 2531)
    assert_eq(t_i8.c, 2533)
    let t_u8 = unsafe { ptr_load[Triple](buf, IMM_U8_HI) }
    assert_eq(t_u8.a, 2001)
    assert_eq(t_u8.b, 2002)

    // Direct register indices.
    let r_i32: i32 = dyn_i32(0).wrapping_sub(dyn_i32(10))
    let r_u16: u16 = dyn_u16((-1 << 16) | 300)
    let t_r_i32 = unsafe { ptr_load[Triple](mid, r_i32) }
    assert_eq(t_r_i32.a, 2461)
    assert_eq(t_r_i32.b, 2462)
    assert_eq(t_r_i32.c, 2463)
    let t_r_u16 = unsafe { ptr_load[Triple](buf, r_u16) }
    assert_eq(t_r_u16.a, 3001)
    assert_eq(t_r_u16.c, 3003)

    // Stack-slot reload indices.
    let s_i16: i16 = dyn_i16(-20)
    let s_u32: u32 = dyn_u32(400)
    let _ = touch_regs(builtin.to[i64](s_i16))
    unsafe { ptr_store[Triple](mid, s_i16, Triple { a: 8801, b: 8802, c: 8803 }) }
    unsafe { ptr_store[Triple](buf, s_u32, Triple { a: 9901, b: 9902, c: 9903 }) }

    let chk1 = unsafe { ptr_load[Triple](buf, 236) }
    let chk2 = unsafe { ptr_load[Triple](buf, 400) }
    assert_eq(chk1.a, 8801)
    assert_eq(chk1.b, 8802)
    assert_eq(chk1.c, 8803)
    assert_eq(chk2.a, 9901)
    assert_eq(chk2.b, 9902)
    assert_eq(chk2.c, 9903)

    let out = chk1.b + chk2.c
    unsafe { free(buf) }
    return out
}

fn main() -> void {
    print_i64(test_u8_elem_size_1())
    print_i64(test_i64_pow2_scaled())
    print_i64(test_triple_non_pow2_scaled())
}
"""

EXPECTED_STDOUT = "186\n14006\n18705\n"


@unittest.skipUnless(
    platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"),
    "requires native Apple Silicon",
)
class DirectAarch64PtrIndex(unittest.TestCase):
    def test_narrow_integer_pointer_indices(self) -> None:
        kova = resolve_kova_bin()
        rt_lib = resolve_rt_lib()
        with tempfile.TemporaryDirectory(prefix="arm64-ptr-index-") as temp:
            root = Path(temp)
            src = root / "ptr_index.kova"
            src.write_text(KOVA_SOURCE)
            outputs: dict[str, str] = {}
            for backend in ("direct-strict", "llvm"):
                exe = root / f"ptr_index_{backend}"
                cache = str(root / f"cache_{backend}")
                env = dict(
                    os.environ,
                    KEEL_SOURCE_ROOT=str(ROOT),
                    KOVA_STD_DIR=str(ROOT / "std"),
                    KEEL_STD_DIR=str(ROOT / "std"),
                    KOVA_DIRECT_TRACE="1",
                    KOVA_GLOBAL_CACHE_DIR=cache,
                    KEEL_GLOBAL_CACHE_DIR=cache,
                )
                if rt_lib:
                    env["KEEL_RT_LIB"] = rt_lib
                build = subprocess.run(
                    [str(kova), "build", f"--backend={backend}", str(src), "-o", str(exe)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=240,
                )
                self.assertEqual(build.returncode, 0, f"{backend} build failed:\n{build.stderr}")
                if backend == "direct-strict":
                    self.assertIn("backend=direct-aarch64", build.stderr)
                run = subprocess.run([str(exe)], env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(run.returncode, 0, f"{backend} run failed:\n{run.stderr}")
                self.assertEqual(run.stdout, EXPECTED_STDOUT, f"{backend} unexpected output")
                outputs[backend] = run.stdout
            self.assertEqual(outputs["direct-strict"], outputs["llvm"])


if __name__ == "__main__":
    unittest.main()
