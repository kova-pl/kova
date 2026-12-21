"""Regression tests for LLVM rotate operand normalization and array-to-slice alignment (R37 PR-03)."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

LLVM_MODES = (
    ("--backend=llvm", "--verify-llvm", "--opt=0"),
    ("--backend=llvm", "--verify-llvm", "--opt=2"),
)


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR definition for function matching {fn_suffix!r}")
    return match.group(0)


def extract_arr_slice_alloca_and_store(fn_ir: str, elem_count: int) -> tuple[str, int, int, str]:
    alloca_match = re.search(
        rf"(?m)^\s*(%arr\.slice[^\s=]*)\s*=\s*alloca\s+\[{elem_count} x [^\]]+\],\s*align\s+(\d+)\b",
        fn_ir,
    )
    if alloca_match is None:
        raise AssertionError(f"Could not find arr.slice alloca for [{elem_count} x ...] in:\n{fn_ir}")
    slot_name = alloca_match.group(1)
    alloca_align = int(alloca_match.group(2))
    store_match = re.search(
        rf"(?m)^\s*store\s+\[{elem_count} x [^\]]+\]\s+[^,\n]+,\s*ptr\s+{re.escape(slot_name)},\s*align\s+(\d+)\b",
        fn_ir,
    )
    if store_match is not None:
        return slot_name, alloca_align, int(store_match.group(1)), "store"
    mem_match = re.search(
        rf"(?m)^\s*call\s+void\s+@llvm\.mem(?:cpy|move|set)\.[a-z0-9.]+\(\s*ptr\s+align\s+(\d+)\s+{re.escape(slot_name)}\b",
        fn_ir,
    )
    if mem_match is not None:
        return slot_name, alloca_align, int(mem_match.group(1)), "memcpy"
    raise AssertionError(
        f"Could not find matching aggregate store or memory intrinsic to {slot_name} in:\n{fn_ir}"
    )


ROTATE_SOURCE = """\
package r37_rotate_operands

pub fn rotl_u32_lit(v: u32) -> u32 {
    return builtin.rotl(v, 5)
}

pub fn rotr_u64_lit(v: u64) -> u64 {
    return builtin.rotr(v, 7)
}

pub fn rotl_u32_from_i64(v: u32, n: i64) -> u32 {
    return builtin.rotl(v, n)
}

pub fn rotr_u32_from_u8(v: u32, n: u8) -> u32 {
    return builtin.rotr(v, n)
}

pub fn rotr_u64_from_u32(v: u64, n: u32) -> u64 {
    return builtin.rotr(v, n)
}

pub fn rotl_u64_from_u8(v: u64, n: u8) -> u64 {
    return builtin.rotl(v, n)
}

pub fn rotl_u16_from_u64(v: u16, n: u64) -> u16 {
    return builtin.rotl(v, n)
}

pub fn rotr_u8_from_u32(v: u8, n: u32) -> u8 {
    return builtin.rotr(v, n)
}

pub fn method_rotl_u32_from_u8(v: u32, n: u8) -> u32 {
    return v.rotl(n)
}

pub fn method_rotr_u64_from_u32(v: u64, n: u32) -> u64 {
    return v.rotr(n)
}

pub fn method_rotl_u16_from_u64(v: u16, n: u64) -> u16 {
    return v.rotl(n)
}

pub fn method_rotr_u8_from_u32(v: u8, n: u32) -> u8 {
    return v.rotr(n)
}

pub fn rotl_diverging_rhs_all(v: u32, flag: bool) -> u32 {
    return builtin.rotl(v, if flag { return 0x11223344 } else { return 0x22334455 })
}

pub fn rotl_diverging_rhs_partial(v: u32, early: bool) -> u32 {
    return builtin.rotl(v, if early { return 0xDEADBEEF } else { 5 })
}

fn main() -> i64 {
    let u32_value: u32 = 0x12345678
    let u64_value: u64 = 0x0123456789ABCDEF
    let u16_value: u16 = 0x1234
    let u8_value: u8 = 0xB3

    // Literal counts (default i64) with u32 and u64 operands
    assert(rotl_u32_lit(u32_value) == 0x468ACF02)
    assert(rotr_u64_lit(u64_value) == 0xDE02468ACF13579B)

    // Direct inline calls with literal counts
    assert(builtin.rotl(u32_value, 5) == 0x468ACF02)
    assert(builtin.rotr(u64_value, 7) == 0xDE02468ACF13579B)

    // Wider and narrower dynamic counts, including 0, width, and > width
    assert(rotl_u32_from_i64(u32_value, 0) == 0x12345678)
    assert(rotl_u32_from_i64(u32_value, 5) == 0x468ACF02)
    assert(rotl_u32_from_i64(u32_value, 32) == 0x12345678)
    assert(rotl_u32_from_i64(u32_value, 37) == 0x468ACF02)

    let s5_u8: u8 = 5
    assert(rotr_u32_from_u8(u32_value, s5_u8) == 0xC091A2B3)

    let s0_u32: u32 = 0
    let s7_u32: u32 = 7
    let s71_u32: u32 = 71
    assert(rotr_u64_from_u32(u64_value, s0_u32) == 0x0123456789ABCDEF)
    assert(rotr_u64_from_u32(u64_value, s7_u32) == 0xDE02468ACF13579B)
    assert(rotr_u64_from_u32(u64_value, s71_u32) == 0xDE02468ACF13579B)

    let s7_u8: u8 = 7
    assert(rotl_u64_from_u8(u64_value, s7_u8) == 0x91A2B3C4D5E6F780)

    let s4_u64: u64 = 4
    assert(rotl_u16_from_u64(u16_value, s4_u64) == 0x2341)

    let s3_u32: u32 = 3
    assert(rotr_u8_from_u32(u8_value, s3_u32) == 0x76)

    // Method-form rotates ($intop.rotl / $intop.rotr) with cross-width shift counts
    assert(method_rotl_u32_from_u8(u32_value, s5_u8) == 0x468ACF02)
    assert(method_rotr_u64_from_u32(u64_value, s7_u32) == 0xDE02468ACF13579B)
    assert(method_rotl_u16_from_u64(u16_value, s4_u64) == 0x2341)
    assert(method_rotr_u8_from_u32(u8_value, s3_u32) == 0x76)

    // Diverging subexpressions in rotate operands
    assert(rotl_diverging_rhs_all(u32_value, true) == 0x11223344)
    assert(rotl_diverging_rhs_all(u32_value, false) == 0x22334455)
    assert(rotl_diverging_rhs_partial(u32_value, true) == 0xDEADBEEF)
    assert(rotl_diverging_rhs_partial(u32_value, false) == 0x468ACF02)

    return 0
}
"""


ARRAY_SLICE_ALIGN_SOURCE = """\
package r37_array_slice_align

@repr(align: 32)
struct Aligned32 {
    value: i64,
}

@repr(align: 64)
struct Aligned64 {
    value: i64,
}

fn read_aligned64_single_slice(s: []Aligned64) -> i64 {
    assert_eq(s.len(), 1)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 64, 0)
    return s[0].value
}

fn write_aligned64_single_slice(s: []mut Aligned64) -> i64 {
    assert_eq(s.len(), 1)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 64, 0)
    s[0] = Aligned64 { value: 777 }
    return s[0].value
}

fn read_aligned64_slice(s: []Aligned64) -> i64 {
    assert_eq(s.len(), 2)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 64, 0)
    return s[0].value + s[1].value
}

fn write_aligned64_slice(s: []mut Aligned64) -> i64 {
    assert_eq(s.len(), 2)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 64, 0)
    s[0] = Aligned64 { value: 111 }
    s[1] = Aligned64 { value: 222 }
    return s[0].value + s[1].value
}

fn write_aligned32_slice(s: []mut Aligned32) -> i64 {
    assert_eq(s.len(), 2)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 32, 0)
    s[0] = Aligned32 { value: 33 }
    s[1] = Aligned32 { value: 44 }
    return s[0].value + s[1].value
}

fn write_u128_slice(s: []mut u128) -> u128 {
    assert_eq(s.len(), 2)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 16, 0)
    let a: u128 = builtin.lossy_to[u128](1000)
    let b: u128 = builtin.lossy_to[u128](2000)
    s[0] = a
    s[1] = b
    return s[0] + s[1]
}

fn write_u8_slice(s: []mut u8) -> i64 {
    assert_eq(s.len(), 4)
    assert_eq(builtin.lossy_to[i64](builtin.addr(s.as_ptr())) % 8, 0)
    s[0] = 10
    s[3] = 32
    return builtin.lossy_to[i64](s[0]) + builtin.lossy_to[i64](s[3])
}

pub fn coerce_aligned64_single_readonly() -> i64 {
    let arr: [1]Aligned64 = [Aligned64 { value: 64 }]
    return read_aligned64_single_slice(arr)
}

pub fn coerce_aligned64_single_mut() -> i64 {
    let mut arr: [1]Aligned64 = [Aligned64 { value: 1 }]
    return write_aligned64_single_slice(arr)
}

pub fn coerce_aligned64_readonly() -> i64 {
    let arr: [2]Aligned64 = [Aligned64 { value: 19 }, Aligned64 { value: 23 }]
    return read_aligned64_slice(arr)
}

pub fn coerce_aligned64_mut() -> i64 {
    let mut arr: [2]Aligned64 = [Aligned64 { value: 1 }, Aligned64 { value: 2 }]
    return write_aligned64_slice(arr)
}

pub fn coerce_aligned32_mut() -> i64 {
    let mut arr: [2]Aligned32 = [Aligned32 { value: 3 }, Aligned32 { value: 4 }]
    return write_aligned32_slice(arr)
}

pub fn coerce_u128_mut() -> u128 {
    let mut arr: [2]u128 = [builtin.lossy_to[u128](5), builtin.lossy_to[u128](6)]
    return write_u128_slice(arr)
}

pub fn coerce_u8_mut() -> i64 {
    let mut arr: [4]u8 = [1, 2, 3, 4]
    return write_u8_slice(arr)
}

fn main() -> i64 {
    assert_eq(coerce_aligned64_single_readonly(), 64)
    assert_eq(coerce_aligned64_single_mut(), 777)
    assert_eq(coerce_aligned64_readonly(), 42)
    assert_eq(coerce_aligned64_mut(), 333)
    assert_eq(coerce_aligned32_mut(), 77)
    assert(coerce_u128_mut() == builtin.lossy_to[u128](3000))
    assert_eq(coerce_u8_mut(), 42)
    return 0
}
"""


class R37LlvmLoweringTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Missing Kova compiler binary: {KOVA}")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="kova-r37-llvm-")))

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["KOVA_NO_DAEMON"] = "1"
        env["KOVA_NO_CACHE"] = "1"
        env["KEEL_GLOBAL_CACHE_DIR"] = str(self.tmp / "cache")
        return env

    def build(self, source: str, flags: tuple[str, ...], name: str) -> Path:
        src_dir = self.tmp / f"{name}_build"
        src_dir.mkdir(parents=True, exist_ok=True)
        src = src_dir / f"{name}.kova"
        src.write_text(source, encoding="utf-8")
        exe_suffix = ".exe" if os.name == "nt" else ""
        exe = self.tmp / f"{name}_{'_'.join(f.strip('-') for f in flags)}{exe_suffix}"
        cache = self.tmp / "cache"
        result = subprocess.run(
            [str(KOVA), "build", *flags, str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            cwd=src_dir,
            env=self._env(),
            timeout=240,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"flags={flags}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return exe

    def emit_llvm(self, source: str, name: str, opt: str = "--opt=0") -> str:
        src_dir = self.tmp / f"{name}_ir"
        src_dir.mkdir(parents=True, exist_ok=True)
        src = src_dir / f"{name}.kova"
        src.write_text(source, encoding="utf-8")
        cache = self.tmp / "cache"
        result = subprocess.run(
            [
                str(KOVA),
                "check",
                str(src),
                "--backend=llvm",
                "--emit-llvm",
                opt,
                f"--global-cache-dir={cache}",
            ],
            capture_output=True,
            text=True,
            cwd=src_dir,
            env=self._env(),
            timeout=240,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"emit-llvm failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result.stdout.replace("\r\n", "\n")

    def run_exe(self, exe: Path) -> str:
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        return run.stdout.replace("\r\n", "\n")

    def test_rotate_intop_operand_normalization(self):
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(ROTATE_SOURCE, flags, name="rotate_operands")
                self.run_exe(exe)

        ir = self.emit_llvm(ROTATE_SOURCE, name="rotate_operands")
        expected_calls = (
            ("rotl_u32_lit", "fshl", "i32"),
            ("rotr_u64_lit", "fshr", "i64"),
            ("rotl_u32_from_i64", "fshl", "i32"),
            ("rotr_u32_from_u8", "fshr", "i32"),
            ("rotr_u64_from_u32", "fshr", "i64"),
            ("rotl_u64_from_u8", "fshl", "i64"),
            ("rotl_u16_from_u64", "fshl", "i16"),
            ("rotr_u8_from_u32", "fshr", "i8"),
            ("method_rotl_u32_from_u8", "fshl", "i32"),
            ("method_rotr_u64_from_u32", "fshr", "i64"),
            ("method_rotl_u16_from_u64", "fshl", "i16"),
            ("method_rotr_u8_from_u32", "fshr", "i8"),
        )
        for fn_name, intrinsic, ty in expected_calls:
            with self.subTest(fn=fn_name):
                fn_ir = extract_function_ir(ir, fn_name)
                self.assertRegex(
                    fn_ir,
                    rf"call\s+{ty}\s+@llvm\.{intrinsic}\.{ty}\(\s*{ty}\s+[^,\n]+,\s*{ty}\s+[^,\n]+,\s*{ty}\s+[^)\n]+\)",
                    fn_ir,
                )

    def test_fixed_array_to_slice_alignment_and_write(self):
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(ARRAY_SLICE_ALIGN_SOURCE, flags, name="array_slice_align")
                self.run_exe(exe)

        ir = self.emit_llvm(ARRAY_SLICE_ALIGN_SOURCE, name="array_slice_align")

        for fn_name, count, expected_align, expected_init_kind in (
            ("coerce_aligned64_single_readonly", 1, 64, "store"),
            ("coerce_aligned64_single_mut", 1, 64, "store"),
            ("coerce_aligned64_readonly", 2, 64, "memcpy"),
            ("coerce_aligned64_mut", 2, 64, "memcpy"),
            ("coerce_aligned32_mut", 2, 32, "store"),
            ("coerce_u128_mut", 2, 16, "store"),
            ("coerce_u8_mut", 4, 8, "store"),
        ):
            with self.subTest(fn=fn_name):
                fn_ir = extract_function_ir(ir, fn_name)
                _, alloca_align, store_align, init_kind = extract_arr_slice_alloca_and_store(
                    fn_ir, count
                )
                self.assertEqual(
                    init_kind,
                    expected_init_kind,
                    f"expected {expected_init_kind} init for {fn_name}, got {init_kind} in:\n{fn_ir}",
                )
                self.assertEqual(
                    alloca_align,
                    store_align,
                    f"alloca align ({alloca_align}) != store align ({store_align}) in:\n{fn_ir}",
                )
                self.assertEqual(
                    alloca_align,
                    expected_align,
                    f"expected align {expected_align}, got {alloca_align} in:\n{fn_ir}",
                )


if __name__ == "__main__":
    unittest.main()
