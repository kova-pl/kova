"""Regression tests for preserving source integer signedness in LLVM pointer indexing."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def resolve_kova_bin() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if configured:
        return Path(configured).resolve(strict=True)
    return (ROOT / "build" / "kova").resolve(strict=True)


PTR_INDEX_SOURCE = """\
import std.mem

extern "C" fn keel_argc() -> i64

struct Triple {
    a: i64,
    b: i64,
    c: i64,
}

@inline(never)
fn load_u8_i8(base: i64, idx: i8) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_i8(base: i64, idx: i8, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_u8_i16(base: i64, idx: i16) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_i16(base: i64, idx: i16, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_u8_i32(base: i64, idx: i32) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_i32(base: i64, idx: i32, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_u8_u8(base: i64, idx: u8) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_u8(base: i64, idx: u8, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_u8_u16(base: i64, idx: u16) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_u16(base: i64, idx: u16, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_u8_u32(base: i64, idx: u32) -> u8 {
    return unsafe { ptr_load[u8](base, idx) }
}

@inline(never)
fn store_u8_u32(base: i64, idx: u32, val: u8) {
    unsafe { ptr_store[u8](base, idx, val) }
}

@inline(never)
fn load_i16_i8(base: i64, idx: i8) -> i16 {
    return unsafe { ptr_load[i16](base, idx) }
}

@inline(never)
fn store_i16_i8(base: i64, idx: i8, val: i16) {
    unsafe { ptr_store[i16](base, idx, val) }
}

@inline(never)
fn load_i16_i16(base: i64, idx: i16) -> i16 {
    return unsafe { ptr_load[i16](base, idx) }
}

@inline(never)
fn store_i16_i16(base: i64, idx: i16, val: i16) {
    unsafe { ptr_store[i16](base, idx, val) }
}

@inline(never)
fn load_i16_i32(base: i64, idx: i32) -> i16 {
    return unsafe { ptr_load[i16](base, idx) }
}

@inline(never)
fn store_i16_i32(base: i64, idx: i32, val: i16) {
    unsafe { ptr_store[i16](base, idx, val) }
}

@inline(never)
fn load_i16_u8(base: i64, idx: u8) -> i16 {
    return unsafe { ptr_load[i16](base, idx) }
}

@inline(never)
fn store_i16_u8(base: i64, idx: u8, val: i16) {
    unsafe { ptr_store[i16](base, idx, val) }
}

@inline(never)
fn load_i32_i8(base: i64, idx: i8) -> i32 {
    return unsafe { ptr_load[i32](base, idx) }
}

@inline(never)
fn store_i32_i8(base: i64, idx: i8, val: i32) {
    unsafe { ptr_store[i32](base, idx, val) }
}

@inline(never)
fn load_i32_i16(base: i64, idx: i16) -> i32 {
    return unsafe { ptr_load[i32](base, idx) }
}

@inline(never)
fn store_i32_i16(base: i64, idx: i16, val: i32) {
    unsafe { ptr_store[i32](base, idx, val) }
}

@inline(never)
fn load_i32_i32(base: i64, idx: i32) -> i32 {
    return unsafe { ptr_load[i32](base, idx) }
}

@inline(never)
fn store_i32_i32(base: i64, idx: i32, val: i32) {
    unsafe { ptr_store[i32](base, idx, val) }
}

@inline(never)
fn load_i32_u8(base: i64, idx: u8) -> i32 {
    return unsafe { ptr_load[i32](base, idx) }
}

@inline(never)
fn store_i32_u8(base: i64, idx: u8, val: i32) {
    unsafe { ptr_store[i32](base, idx, val) }
}

@inline(never)
fn load_i64_i8(base: i64, idx: i8) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_i8(base: i64, idx: i8, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_i64_i16(base: i64, idx: i16) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_i16(base: i64, idx: i16, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_i64_i32(base: i64, idx: i32) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_i32(base: i64, idx: i32, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_i64_u8(base: i64, idx: u8) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_u8(base: i64, idx: u8, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_i64_u16(base: i64, idx: u16) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_u16(base: i64, idx: u16, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_i64_u32(base: i64, idx: u32) -> i64 {
    return unsafe { ptr_load[i64](base, idx) }
}

@inline(never)
fn store_i64_u32(base: i64, idx: u32, val: i64) {
    unsafe { ptr_store[i64](base, idx, val) }
}

@inline(never)
fn load_triple_i8(base: i64, idx: i8) -> Triple {
    return unsafe { ptr_load[Triple](base, idx) }
}

@inline(never)
fn store_triple_i8(base: i64, idx: i8, val: Triple) {
    unsafe { ptr_store[Triple](base, idx, val) }
}

@inline(never)
fn load_triple_i16(base: i64, idx: i16) -> Triple {
    return unsafe { ptr_load[Triple](base, idx) }
}

@inline(never)
fn store_triple_i16(base: i64, idx: i16, val: Triple) {
    unsafe { ptr_store[Triple](base, idx, val) }
}

@inline(never)
fn load_triple_i32(base: i64, idx: i32) -> Triple {
    return unsafe { ptr_load[Triple](base, idx) }
}

@inline(never)
fn store_triple_i32(base: i64, idx: i32, val: Triple) {
    unsafe { ptr_store[Triple](base, idx, val) }
}

@inline(never)
fn load_triple_u8(base: i64, idx: u8) -> Triple {
    return unsafe { ptr_load[Triple](base, idx) }
}

@inline(never)
fn store_triple_u8(base: i64, idx: u8, val: Triple) {
    unsafe { ptr_store[Triple](base, idx, val) }
}

fn check_u8(zero: i64) {
    assert_eq(builtin.size_of[u8](), 1)
    let base = keel_typed_alloc_raw[u8](33024)
    for i in 0..33024 {
        unsafe { ptr_store[u8](base, i, builtin.lossy_to[u8]((i * 3 + 7) % 251)) }
    }
    let mid = base + builtin.size_of[u8]() * 320

    let n1_i8: i8 = builtin.lossy_to[i8](zero - 1)
    let n128_i8: i8 = builtin.lossy_to[i8](zero - 128)
    let n129_i16: i16 = builtin.lossy_to[i16](zero - 129)
    let n300_i16: i16 = builtin.lossy_to[i16](zero - 300)
    let n320_i32: i32 = builtin.lossy_to[i32](zero - 320)
    let p200_u8: u8 = builtin.lossy_to[u8](zero + 200)
    let p255_u8: u8 = builtin.lossy_to[u8](zero + 255)
    let p32768_u16: u16 = builtin.lossy_to[u16](zero + 32768)
    let p32775_u16: u16 = builtin.lossy_to[u16](zero + 32775)
    let p32900_u32: u32 = builtin.lossy_to[u32](zero + 32900)

    assert_eq(builtin.lossy_to[i64](load_u8_i8(mid, n1_i8)), (319 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_i8(mid, n128_i8)), (192 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_i16(mid, n129_i16)), (191 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_i16(mid, n300_i16)), (20 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_i32(mid, n320_i32)), (0 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_u8(mid, p200_u8)), (520 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_u8(base, p255_u8)), (255 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_u16(base, p32768_u16)), (32768 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_u16(base, p32775_u16)), (32775 * 3 + 7) % 251)
    assert_eq(builtin.lossy_to[i64](load_u8_u32(base, p32900_u32)), (32900 * 3 + 7) % 251)

    store_u8_i8(mid, n1_i8, builtin.lossy_to[u8](11))
    store_u8_i8(mid, n128_i8, builtin.lossy_to[u8](22))
    store_u8_i16(mid, n129_i16, builtin.lossy_to[u8](33))
    store_u8_i16(mid, n300_i16, builtin.lossy_to[u8](44))
    store_u8_i32(mid, n320_i32, builtin.lossy_to[u8](55))
    store_u8_u8(mid, p200_u8, builtin.lossy_to[u8](66))
    store_u8_u16(base, p32775_u16, builtin.lossy_to[u8](77))
    store_u8_u32(base, p32900_u32, builtin.lossy_to[u8](88))

    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 319) }), 11)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 192) }), 22)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 191) }), 33)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 20) }), 44)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 0) }), 55)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 520) }), 66)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 32775) }), 77)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[u8](base, 32900) }), 88)
}

fn check_i16(zero: i64) {
    assert_eq(builtin.size_of[i16](), 2)
    let base = keel_typed_alloc_raw[i16](400)
    for i in 0..400 {
        unsafe { ptr_store[i16](base, i, builtin.lossy_to[i16](i * 17 - 1000)) }
    }
    let mid = base + builtin.size_of[i16]() * 200

    let n1_i8: i8 = builtin.lossy_to[i8](zero - 1)
    let n128_i8: i8 = builtin.lossy_to[i8](zero - 128)
    let n199_i16: i16 = builtin.lossy_to[i16](zero - 199)
    let n150_i32: i32 = builtin.lossy_to[i32](zero - 150)
    let p150_u8: u8 = builtin.lossy_to[u8](zero + 150)

    assert_eq(builtin.lossy_to[i64](load_i16_i8(mid, n1_i8)), 199 * 17 - 1000)
    assert_eq(builtin.lossy_to[i64](load_i16_i8(mid, n128_i8)), 72 * 17 - 1000)
    assert_eq(builtin.lossy_to[i64](load_i16_i16(mid, n199_i16)), 1 * 17 - 1000)
    assert_eq(builtin.lossy_to[i64](load_i16_i32(mid, n150_i32)), 50 * 17 - 1000)
    assert_eq(builtin.lossy_to[i64](load_i16_u8(mid, p150_u8)), 350 * 17 - 1000)

    store_i16_i8(mid, n1_i8, builtin.lossy_to[i16](-111))
    store_i16_i8(mid, n128_i8, builtin.lossy_to[i16](-222))
    store_i16_i16(mid, n199_i16, builtin.lossy_to[i16](-333))
    store_i16_i32(mid, n150_i32, builtin.lossy_to[i16](-444))
    store_i16_u8(mid, p150_u8, builtin.lossy_to[i16](555))

    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i16](base, 199) }), -111)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i16](base, 72) }), -222)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i16](base, 1) }), -333)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i16](base, 50) }), -444)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i16](base, 350) }), 555)
}

fn check_i32(zero: i64) {
    assert_eq(builtin.size_of[i32](), 4)
    let base = keel_typed_alloc_raw[i32](400)
    for i in 0..400 {
        unsafe { ptr_store[i32](base, i, builtin.lossy_to[i32](i * 101 - 5000)) }
    }
    let mid = base + builtin.size_of[i32]() * 200

    let n1_i8: i8 = builtin.lossy_to[i8](zero - 1)
    let n128_i8: i8 = builtin.lossy_to[i8](zero - 128)
    let n180_i16: i16 = builtin.lossy_to[i16](zero - 180)
    let n200_i32: i32 = builtin.lossy_to[i32](zero - 200)
    let p199_u8: u8 = builtin.lossy_to[u8](zero + 199)

    assert_eq(builtin.lossy_to[i64](load_i32_i8(mid, n1_i8)), 199 * 101 - 5000)
    assert_eq(builtin.lossy_to[i64](load_i32_i8(mid, n128_i8)), 72 * 101 - 5000)
    assert_eq(builtin.lossy_to[i64](load_i32_i16(mid, n180_i16)), 20 * 101 - 5000)
    assert_eq(builtin.lossy_to[i64](load_i32_i32(mid, n200_i32)), 0 * 101 - 5000)
    assert_eq(builtin.lossy_to[i64](load_i32_u8(mid, p199_u8)), 399 * 101 - 5000)

    store_i32_i8(mid, n1_i8, builtin.lossy_to[i32](-1001))
    store_i32_i8(mid, n128_i8, builtin.lossy_to[i32](-2002))
    store_i32_i16(mid, n180_i16, builtin.lossy_to[i32](-3003))
    store_i32_i32(mid, n200_i32, builtin.lossy_to[i32](-4004))
    store_i32_u8(mid, p199_u8, builtin.lossy_to[i32](5005))

    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i32](base, 199) }), -1001)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i32](base, 72) }), -2002)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i32](base, 20) }), -3003)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i32](base, 0) }), -4004)
    assert_eq(builtin.lossy_to[i64](unsafe { ptr_load[i32](base, 399) }), 5005)
}

fn check_i64(zero: i64) {
    assert_eq(builtin.size_of[i64](), 8)
    let base = keel_typed_alloc_raw[i64](400)
    for i in 0..400 {
        unsafe { ptr_store[i64](base, i, i * 1000 + 13) }
    }
    let mid = base + builtin.size_of[i64]() * 200

    let n1_i8: i8 = builtin.lossy_to[i8](zero - 1)
    let n128_i8: i8 = builtin.lossy_to[i8](zero - 128)
    let n190_i16: i16 = builtin.lossy_to[i16](zero - 190)
    let n200_i32: i32 = builtin.lossy_to[i32](zero - 200)
    let p195_u8: u8 = builtin.lossy_to[u8](zero + 195)
    let p180_u16: u16 = builtin.lossy_to[u16](zero + 180)
    let p170_u32: u32 = builtin.lossy_to[u32](zero + 170)

    assert_eq(load_i64_i8(mid, n1_i8), 199013)
    assert_eq(load_i64_i8(mid, n128_i8), 72013)
    assert_eq(load_i64_i16(mid, n190_i16), 10013)
    assert_eq(load_i64_i32(mid, n200_i32), 13)
    assert_eq(load_i64_u8(mid, p195_u8), 395013)
    assert_eq(load_i64_u16(mid, p180_u16), 380013)
    assert_eq(load_i64_u32(mid, p170_u32), 370013)

    store_i64_i8(mid, n1_i8, -11)
    store_i64_i8(mid, n128_i8, -22)
    store_i64_i16(mid, n190_i16, -33)
    store_i64_i32(mid, n200_i32, -44)
    store_i64_u8(mid, p195_u8, 55)
    store_i64_u16(mid, p180_u16, 66)
    store_i64_u32(mid, p170_u32, 77)

    assert_eq(unsafe { ptr_load[i64](base, 199) }, -11)
    assert_eq(unsafe { ptr_load[i64](base, 72) }, -22)
    assert_eq(unsafe { ptr_load[i64](base, 10) }, -33)
    assert_eq(unsafe { ptr_load[i64](base, 0) }, -44)
    assert_eq(unsafe { ptr_load[i64](base, 395) }, 55)
    assert_eq(unsafe { ptr_load[i64](base, 380) }, 66)
    assert_eq(unsafe { ptr_load[i64](base, 370) }, 77)
}

fn check_triple(zero: i64) {
    assert_eq(builtin.size_of[Triple](), 24)
    let base = keel_typed_alloc_raw[Triple](400)
    for i in 0..400 {
        unsafe { ptr_store[Triple](base, i, Triple { a: i, b: i * 10, c: i * 100 }) }
    }
    let mid = base + builtin.size_of[Triple]() * 200

    let n1_i8: i8 = builtin.lossy_to[i8](zero - 1)
    let n128_i8: i8 = builtin.lossy_to[i8](zero - 128)
    let n195_i16: i16 = builtin.lossy_to[i16](zero - 195)
    let n200_i32: i32 = builtin.lossy_to[i32](zero - 200)
    let p199_u8: u8 = builtin.lossy_to[u8](zero + 199)

    let t1 = load_triple_i8(mid, n1_i8)
    assert_eq(t1.a, 199)
    assert_eq(t1.b, 1990)
    assert_eq(t1.c, 19900)

    let t2 = load_triple_i8(mid, n128_i8)
    assert_eq(t2.a, 72)
    assert_eq(t2.b, 720)
    assert_eq(t2.c, 7200)

    let t3 = load_triple_i16(mid, n195_i16)
    assert_eq(t3.a, 5)
    assert_eq(t3.b, 50)
    assert_eq(t3.c, 500)

    let t4 = load_triple_i32(mid, n200_i32)
    assert_eq(t4.a, 0)
    assert_eq(t4.b, 0)
    assert_eq(t4.c, 0)

    let t5 = load_triple_u8(mid, p199_u8)
    assert_eq(t5.a, 399)
    assert_eq(t5.b, 3990)
    assert_eq(t5.c, 39900)

    store_triple_i8(mid, n1_i8, Triple { a: -1, b: -10, c: -100 })
    store_triple_i8(mid, n128_i8, Triple { a: -2, b: -20, c: -200 })
    store_triple_i16(mid, n195_i16, Triple { a: -3, b: -30, c: -300 })
    store_triple_i32(mid, n200_i32, Triple { a: -4, b: -40, c: -400 })
    store_triple_u8(mid, p199_u8, Triple { a: 9, b: 90, c: 900 })

    let v1 = unsafe { ptr_load[Triple](base, 199) }
    assert_eq(v1.a, -1)
    assert_eq(v1.b, -10)
    assert_eq(v1.c, -100)

    let v2 = unsafe { ptr_load[Triple](base, 72) }
    assert_eq(v2.a, -2)
    assert_eq(v2.b, -20)
    assert_eq(v2.c, -200)

    let v3 = unsafe { ptr_load[Triple](base, 5) }
    assert_eq(v3.a, -3)
    assert_eq(v3.b, -30)
    assert_eq(v3.c, -300)

    let v4 = unsafe { ptr_load[Triple](base, 0) }
    assert_eq(v4.a, -4)
    assert_eq(v4.b, -40)
    assert_eq(v4.c, -400)

    let v5 = unsafe { ptr_load[Triple](base, 399) }
    assert_eq(v5.a, 9)
    assert_eq(v5.b, 90)
    assert_eq(v5.c, 900)
}

fn main() -> i64 {
    let zero = unsafe { keel_argc() } - 1
    let arena = ArenaMgr.create(ByteSize.b(131072))
    defer arena.destroy()
    with (mem: arena) {
        check_u8(zero)
        check_i16(zero)
        check_i32(zero)
        check_i64(zero)
        check_triple(zero)
    }
    println("r25_llvm_ptr_index_ok")
    return 0
}
"""


class TestLlvmPointerIndexSignedness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="kova_r25_ptr_index_")
        self.work = Path(self.tmpdir.name)
        self.kova = resolve_kova_bin()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _build_and_run(self, mode_name: str, extra_flags: tuple[str, ...]) -> None:
        src = self.work / f"ptr_index_{mode_name}.kova"
        exe = self.work / (
            f"ptr_index_{mode_name}.exe" if os.name == "nt" else f"ptr_index_{mode_name}"
        )
        src.write_text(PTR_INDEX_SOURCE, encoding="utf-8")

        env = dict(os.environ, KOVA_NO_CACHE="1")
        build_cmd = [
            str(self.kova),
            "build",
            str(src),
            "--backend=llvm",
            "--verify-llvm",
            *extra_flags,
            "-o",
            str(exe),
        ]
        build = subprocess.run(
            build_cmd,
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"build failed ({mode_name}): {build_cmd}\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
        )

        run = subprocess.run(
            [str(exe)],
            cwd=self.work,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            run.returncode,
            0,
            f"run failed ({mode_name}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        self.assertEqual(run.stdout.strip(), "r25_llvm_ptr_index_ok")

    def test_llvm_ptr_index_signedness_opt0(self) -> None:
        self._build_and_run("opt0", ("--opt=0",))

    def test_llvm_ptr_index_signedness_release(self) -> None:
        self._build_and_run("release", ("--release",))


if __name__ == "__main__":
    unittest.main()
