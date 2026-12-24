"""Regression tests for LLVM FOR loop widening of narrow range endpoints."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


MATRIX_SOURCE = """fn count_u8_excl(start: i32, end: u8) -> i64 {
    let mut count: i64 = 0
    for _i in start..end {
        count += 1
    }
    return count
}

fn count_u8_incl(start: i32, end: u8) -> i64 {
    let mut count: i64 = 0
    for _i in start..=end {
        count += 1
    }
    return count
}

fn count_u16_excl(start: i64, end: u16) -> i64 {
    let mut count: i64 = 0
    for _i in start..end {
        count += 1
    }
    return count
}

fn count_i8_excl(start: i32, end: i8) -> i64 {
    let mut count: i64 = 0
    for _i in start..end {
        count += 1
    }
    return count
}

fn count_i32_excl(start: i32, end: i32) -> i64 {
    let mut count: i64 = 0
    for _i in start..end {
        count += 1
    }
    return count
}

fn count_u8_break_excl(start: i32, end: u8, stop: i32) -> i64 {
    let mut count: i64 = 0
    for i in start..end {
        if i == stop {
            break
        }
        count += 1
    }
    return count
}

fn count_u8_break_incl(start: i32, end: u8, stop: i32) -> i64 {
    let mut count: i64 = 0
    for i in start..=end {
        if i == stop {
            break
        }
        count += 1
    }
    return count
}

fn count_u8_continue_excl(start: i32, end: u8) -> i64 {
    let mut count: i64 = 0
    for i in start..end {
        if i % 2 == 0 {
            continue
        }
        count += 1
    }
    return count
}

fn count_u8_continue_and_break_incl(start: i32, end: u8, stop: i32) -> i64 {
    let mut count: i64 = 0
    for i in start..=end {
        if i % 3 == 0 {
            continue
        }
        if i == stop {
            break
        }
        count += 1
    }
    return count
}

fn main() -> i64 {
    let s32_zero: i32 = 0
    let s32_ten: i32 = 10
    let s32_fifteen: i32 = 15
    let s64_zero: i64 = 0
    let end_u8_200: u8 = 200
    let end_u8_zero: u8 = 0
    let end_u16_max: u16 = 65535
    let end_i8_neg: i8 = -1

    // Parameter-typed endpoints (avoiding literal contextual inference)
    assert_eq(count_u8_excl(s32_zero, end_u8_200), 200)
    assert_eq(count_u8_incl(s32_zero, end_u8_200), 201)
    assert_eq(count_u16_excl(s64_zero, end_u16_max), 65535)
    assert_eq(count_i8_excl(s32_zero, end_i8_neg), 0)
    assert_eq(count_u8_excl(s32_zero, end_u8_zero), 0)
    assert_eq(count_i32_excl(s32_ten, s32_fifteen), 5)

    // Local-variable-typed endpoints directly in FOR ranges
    let mut local_u8_excl: i64 = 0
    for _i in s32_zero..end_u8_200 {
        local_u8_excl += 1
    }
    assert_eq(local_u8_excl, 200)

    let mut local_u8_incl: i64 = 0
    for _i in s32_zero..=end_u8_200 {
        local_u8_incl += 1
    }
    assert_eq(local_u8_incl, 201)

    let mut local_u16_excl: i64 = 0
    for _i in s64_zero..end_u16_max {
        local_u16_excl += 1
    }
    assert_eq(local_u16_excl, 65535)

    let mut local_i8_excl: i64 = 0
    for _i in s32_zero..end_i8_neg {
        local_i8_excl += 1
    }
    assert_eq(local_i8_excl, 0)

    // Control flow invariants: break and continue with narrow unsigned endpoints
    assert_eq(count_u8_break_excl(s32_zero, end_u8_200, 150), 150)
    assert_eq(count_u8_break_incl(s32_zero, end_u8_200, 150), 150)
    assert_eq(count_u8_continue_excl(s32_zero, end_u8_200), 100)
    assert_eq(count_u8_continue_and_break_incl(s32_zero, end_u8_200, 190), 126)

    return 0
}
"""


def _extract_fn_ir(ir: str, name: str) -> str:
    match = re.search(
        rf'(?ms)^define [^\n]*@"?(?:kova_fn_)?{re.escape(name)}"?\([^\n]*\n(.*?)^\}}',
        ir,
    )
    if match is None:
        raise AssertionError(f"missing LLVM IR definition for function {name!r}")
    return match.group(1)


class R23ForEndSignednessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-r23-for-end-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.env = {
            **os.environ,
            "KOVA_NO_CACHE": "1",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_CGU_COUNT": "1",
        }

    def _write_source(self, name: str, content: str) -> Path:
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def test_for_range_endpoint_matrix_runtime(self):
        source = self._write_source("r23_for_end.kova", MATRIX_SOURCE)
        for opt in (0, 2):
            with self.subTest(opt=opt):
                binary = self.directory / (
                    f"r23_for_end_o{opt}.exe" if os.name == "nt" else f"r23_for_end_o{opt}"
                )
                build = subprocess.run(
                    [str(COMPILER), "build", str(source), f"--opt={opt}", "--verify-llvm", "-o", str(binary)],
                    cwd=self.directory,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
                run = subprocess.run(
                    [str(binary)],
                    cwd=self.directory,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_llvm_ir_uses_source_signedness_for_widened_endpoints(self):
        source = self._write_source("r23_for_end_ir.kova", MATRIX_SOURCE)
        res = subprocess.run(
            [str(COMPILER), "check", str(source), "--emit-llvm", "--opt=0"],
            cwd=self.directory,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        ir = res.stdout

        u8_excl_ir = _extract_fn_ir(ir, "count_u8_excl")
        self.assertRegex(u8_excl_ir, r"\bzext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertNotRegex(u8_excl_ir, r"\bsext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertRegex(u8_excl_ir, r"\bicmp\s+slt\s+i32\b")

        u8_incl_ir = _extract_fn_ir(ir, "count_u8_incl")
        self.assertRegex(u8_incl_ir, r"\bzext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertNotRegex(u8_incl_ir, r"\bsext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertRegex(u8_incl_ir, r"\bicmp\s+sle\s+i32\b")

        u16_excl_ir = _extract_fn_ir(ir, "count_u16_excl")
        self.assertRegex(u16_excl_ir, r"\bzext\s+i16\s+[^\n]+\s+to\s+i64\b")
        self.assertNotRegex(u16_excl_ir, r"\bsext\s+i16\s+[^\n]+\s+to\s+i64\b")
        self.assertRegex(u16_excl_ir, r"\bicmp\s+slt\s+i64\b")

        i8_excl_ir = _extract_fn_ir(ir, "count_i8_excl")
        self.assertRegex(i8_excl_ir, r"\bsext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertNotRegex(i8_excl_ir, r"\bzext\s+i8\s+[^\n]+\s+to\s+i32\b")
        self.assertRegex(i8_excl_ir, r"\bicmp\s+slt\s+i32\b")


if __name__ == "__main__":
    unittest.main()
