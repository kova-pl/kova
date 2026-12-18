"""Regression tests for AArch64 direct backend fixed-array bounds checking."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest

from test_direct_aarch64_macos_e2e import ROOT, resolve_kova_bin, resolve_rt_lib


EXPECTED_KIND = b"BoundsOutOfRange\0"
EXPECTED_MSG = b"fixed array index is out of bounds"


PROGRAM = """extern "C" fn getchar() -> i32

fn read_byte() -> i64 {
    return builtin.to[i64](unsafe { getchar() })
}

fn check_get_4(idx: i64) -> i64 {
    let arr: [4]i64 = [10, 20, 30, 40]
    return arr[idx]
}

fn check_get_u64(idx: u64) -> i64 {
    let arr: [4]i64 = [10, 20, 30, 40]
    return arr[idx]
}

fn check_get_i8(idx: i8) -> i64 {
    let arr: [4]i64 = [10, 20, 30, 40]
    return arr[idx]
}

fn check_get_i16(idx: i16) -> i64 {
    let arr: [4]i64 = [10, 20, 30, 40]
    return arr[idx]
}

fn check_get_i32(idx: i32) -> i64 {
    let arr: [4]i64 = [10, 20, 30, 40]
    return arr[idx]
}

fn check_get_u8_256(idx: u8) -> i64 {
    let mut buf: [256]i64 = [0; 256]
    buf[200] = 777
    return buf[idx]
}

fn check_set_4(idx: i64, val: i64) -> i64 {
    let mut arr: [4]i64 = [10, 20, 30, 40]
    arr[idx] = val
    return arr[idx]
}

fn check_copy_update(idx: i64, val: i64) -> i64 {
    let orig: [4]i64 = [10, 20, 30, 40]
    let mut copy: [4]i64 = orig
    copy[idx] = val
    assert(orig[2] == 30)
    return copy[idx]
}

fn check_zero_len(idx: i64) -> i64 {
    let empty: [0]i64 = []
    return empty[idx]
}

fn check_nested_get(r: i64, c: i64) -> i64 {
    let grid: [2][3]i64 = [[1, 2, 3], [4, 5, 6]]
    return grid[r][c]
}

fn check_nested_set(r: i64, c: i64, val: i64) -> i64 {
    let mut grid: [2][3]i64 = [[1, 2, 3], [4, 5, 6]]
    grid[r][c] = val
    return grid[r][c]
}

fn main() {
    let case_id = read_byte()
    let arg0 = read_byte()
    let arg1 = read_byte()

    if case_id == 0 {
        // Valid paths: [4]T indices 0 & 3, u8 with high bit set, assignment, copy-update, nested.
        assert(check_get_4(arg0) == 10)
        assert(check_get_4(arg1) == 40)
        let hi_u8: u8 = builtin.truncate[u8](arg0 + 200)
        assert(check_get_u8_256(hi_u8) == 777)
        assert(check_set_4(arg0 + 2, 99) == 99)
        assert(check_copy_update(arg0 + 2, 88) == 88)
        assert(check_nested_get(arg0 + 1, arg0 + 2) == 6)
        assert(check_nested_set(arg0 + 1, arg0 + 2, 60) == 60)
        print_i64(42)
        return
    }
    if case_id == 1 {
        // [4]T index == 4
        print_i64(check_get_4(arg0))
        return
    }
    if case_id == 2 {
        // [4]T index == -1
        print_i64(check_get_4(arg0 - 1))
        return
    }
    if case_id == 3 {
        // Dynamic huge i64 index (> u32::MAX)
        let huge: i64 = (arg0 << 32) + 1
        print_i64(check_get_4(huge))
        return
    }
    if case_id == 4 {
        // Dynamic huge u64 index (high bit set)
        let huge_u: u64 = builtin.bitcast[u64](arg0 - 2)
        print_i64(check_get_u64(huge_u))
        return
    }
    if case_id == 5 {
        // Narrow signed negative i8 index
        let neg8: i8 = builtin.truncate[i8](arg0 - 1)
        print_i64(check_get_i8(neg8))
        return
    }
    if case_id == 6 {
        // Narrow signed negative i16 index
        let neg16: i16 = builtin.truncate[i16](arg0 - 1)
        print_i64(check_get_i16(neg16))
        return
    }
    if case_id == 7 {
        // Narrow signed negative i32 index
        let neg32: i32 = builtin.truncate[i32](arg0 - 1)
        print_i64(check_get_i32(neg32))
        return
    }
    if case_id == 8 {
        // ARRAY_SET out of bounds (index == 4)
        print_i64(check_set_4(arg0, 99))
        return
    }
    if case_id == 9 {
        // ARRAY_SET negative index (-1)
        print_i64(check_set_4(arg0 - 1, 99))
        return
    }
    if case_id == 10 {
        // Zero-length array index 0
        print_i64(check_zero_len(arg0))
        return
    }
    if case_id == 11 {
        // Zero-length array index -1
        print_i64(check_zero_len(arg0 - 1))
        return
    }
    if case_id == 12 {
        // Nested array outer index OOB
        print_i64(check_nested_get(arg0, arg1))
        return
    }
    if case_id == 13 {
        // Nested array inner index OOB
        print_i64(check_nested_get(arg0, arg1))
        return
    }
    if case_id == 14 {
        // Nested array inner negative index
        print_i64(check_nested_get(arg0, arg1 - 1))
        return
    }
    if case_id == 15 {
        // Nested array assignment inner OOB
        print_i64(check_nested_set(arg0, arg1, 77))
        return
    }
}
"""


TRAP_CASES = [
    ("oob_len_4", bytes([1, 4, 0])),
    ("oob_neg_i64", bytes([2, 0, 0])),
    ("oob_huge_i64", bytes([3, 1, 0])),
    ("oob_huge_u64", bytes([4, 1, 0])),
    ("oob_neg_i8", bytes([5, 0, 0])),
    ("oob_neg_i16", bytes([6, 0, 0])),
    ("oob_neg_i32", bytes([7, 0, 0])),
    ("oob_set_len_4", bytes([8, 4, 0])),
    ("oob_set_neg", bytes([9, 0, 0])),
    ("oob_zero_len_0", bytes([10, 0, 0])),
    ("oob_zero_len_neg", bytes([11, 0, 0])),
    ("oob_nested_outer", bytes([12, 2, 0])),
    ("oob_nested_inner", bytes([13, 1, 3])),
    ("oob_nested_inner_neg", bytes([14, 0, 0])),
    ("oob_nested_set_inner", bytes([15, 1, 3])),
]


@unittest.skipUnless(
    platform.system() in ("Darwin", "Linux") and platform.machine() in ("arm64", "aarch64"),
    "requires native AArch64 (macOS or Linux)",
)
class DirectAarch64ArrayBoundsTests(unittest.TestCase):
    def test_fixed_array_bounds_direct_strict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="arm64-array-bounds-") as temp:
            root = Path(temp)
            src = root / "array_bounds.kova"
            src.write_text(PROGRAM)
            exe = root / "array_bounds"
            cache = str(root / "cache")
            env = dict(
                os.environ,
                KEEL_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
                KEEL_STD_DIR=str(ROOT / "std"),
                KOVA_DIRECT_TRACE="1",
                KOVA_GLOBAL_CACHE_DIR=cache,
                KEEL_GLOBAL_CACHE_DIR=cache,
                KOVA_LOCAL_CACHE_DIR=str(root / "local-cache"),
                KEEL_LOCAL_CACHE_DIR=str(root / "local-cache"),
            )
            if runtime := resolve_rt_lib():
                env["KEEL_RT_LIB"] = runtime

            build = subprocess.run(
                [str(resolve_kova_bin()), "build", "--backend=direct-strict", str(src), "-o", str(exe)],
                env=env,
                capture_output=True,
                text=True,
                timeout=240,
            )
            self.assertEqual(build.returncode, 0, f"direct-strict build failed:\n{build.stdout}\n{build.stderr}")
            self.assertIn("backend=direct-aarch64", build.stderr)

            valid = subprocess.run(
                [str(exe)],
                input=bytes([0, 0, 3]),
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(valid.returncode, 0, valid.stderr)
            self.assertEqual(valid.stdout.strip(), b"42")

            for name, payload in TRAP_CASES:
                with self.subTest(case=name):
                    crash = root / f"trap_{name}"
                    crash.unlink(missing_ok=True)
                    run = subprocess.run(
                        [str(exe)],
                        input=payload,
                        capture_output=True,
                        env=dict(env, KEEL_CRASH_OUT=str(crash)),
                        timeout=15,
                    )
                    self.assertNotEqual(run.returncode, 0, f"{name} unexpectedly succeeded")
                    self.assertIn(EXPECTED_MSG, run.stderr)
                    self.assertTrue(crash.exists(), f"{name} did not emit crash record")
                    self.assertIn(EXPECTED_KIND, crash.read_bytes())


if __name__ == "__main__":
    unittest.main()
