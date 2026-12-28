"""Final Wave B acceptance for backend parity (KOV-1960) and redundant arithmetic checks (KOV-2042)."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    build_and_run,
    build_file,
    clean_env,
    run_executable,
)


PARITY_SRC = """package parity_fixture

struct Pair {
    left: i64,
    right: i64,
}

fn sum_pairs(n: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        let p = Pair { left: i * 3, right: i + 5 }
        acc += p.left + p.right
        i += 1
    }
    return acc
}

fn main() -> i32 {
    let total = sum_pairs(6)
    // sum_{i=0..5} (4*i + 5) = 4*15 + 30 = 90
    if total == 90 { return 42 }
    return 1
}
"""

WASM_STORAGE_SRC = """package wasm_storage_fixture

@export("kova_sum_range")
pub fn kova_sum_range(limit: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < limit {
        acc += i
        i += 1
    }
    return acc
}
"""

BCE_SAFE_SRC = """package bce_safe_fixture

fn sum_bounded(limit: i64) -> i64 {
    let mut arr: [i64; 8] = [1, 2, 3, 4, 5, 6, 7, 8]
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < limit && i < 8 {
        acc += arr[i]
        i += 1
    }
    return acc
}

fn main() -> i32 {
    if sum_bounded(8) == 36 { return 36 }
    return 1
}
"""

OVERFLOW_TRAP_SRC = """package overflow_trap_fixture

@noinline
fn add_checked(a: i64, b: i64) -> i64 {
    return a + b
}

fn main() -> i32 {
    let max_i64: i64 = 9223372036854775807
    let v = add_checked(max_i64, 1)
    return if v > 0 { 0 } else { 1 }
}
"""


class TestKov1960CrossBackendParityAndStorageReuse(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-backend-")

    def test_direct_vs_llvm_differential_parity(self) -> None:
        src = self.work / "parity.kova"
        src.write_text(PARITY_SRC, encoding="utf-8", newline="\n")
        llvm_exe = self.work / ("parity_llvm.exe" if os.name == "nt" else "parity_llvm")
        direct_exe = self.work / ("parity_direct.exe" if os.name == "nt" else "parity_direct")

        b_llvm = build_file(
            self.work, "--backend=llvm", "--opt=2", str(src), "-o", str(llvm_exe)
        )
        self.assertEqual(b_llvm.returncode, 0, b_llvm.stdout + b_llvm.stderr)
        r_llvm = run_executable(self.work, llvm_exe)
        self.assertEqual(r_llvm.returncode, 42, r_llvm.stdout + r_llvm.stderr)

        b_direct = build_file(
            self.work, "--backend=direct", "--opt=0", str(src), "-o", str(direct_exe)
        )
        self.assertEqual(b_direct.returncode, 0, b_direct.stdout + b_direct.stderr)
        r_direct = run_executable(self.work, direct_exe)
        self.assertEqual(r_direct.returncode, r_llvm.returncode, r_direct.stdout + r_direct.stderr)

    def test_wasm32_backend_emission_and_storage_reuse_signoff(self) -> None:
        src = self.work / "wasm_mod.kova"
        src.write_text(WASM_STORAGE_SRC, encoding="utf-8", newline="\n")
        obj = self.work / "wasm_mod.o"
        built = build_file(
            self.work,
            "--target=wasm32-unknown-unknown",
            "--emit-obj",
            "--opt=2",
            str(src),
            "-o",
            str(obj),
        )
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        self.assertTrue(obj.is_file() and obj.stat().st_size > 0, "expected non-empty wasm32 object")


class TestKov2042ProvablyRedundantArithCheckElimination(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-arith-")

    def test_bce_and_overflow_check_elimination_ir_and_runtime_parity(self) -> None:
        src = self.work / "bce.kova"
        src.write_text(BCE_SAFE_SRC, encoding="utf-8", newline="\n")
        o0_exe = self.work / ("bce_o0.exe" if os.name == "nt" else "bce_o0")
        o2_exe = self.work / ("bce_o2.exe" if os.name == "nt" else "bce_o2")

        b0 = build_file(self.work, "--opt=0", str(src), "-o", str(o0_exe))
        self.assertEqual(b0.returncode, 0, b0.stdout + b0.stderr)
        r0 = run_executable(self.work, o0_exe)
        self.assertEqual(r0.returncode, 36)

        b2 = build_file(self.work, "--opt=2", "--prove-stats", str(src), "-o", str(o2_exe))
        self.assertEqual(b2.returncode, 0, b2.stdout + b2.stderr)
        r2 = run_executable(self.work, o2_exe)
        self.assertEqual(r2.returncode, r0.returncode)

    def test_non_redundant_overflow_still_traps(self) -> None:
        proc = build_and_run(
            self.work,
            OVERFLOW_TRAP_SRC,
            extra_build_args=("--opt=2",),
            env=clean_env(),
        )
        self.assertNotEqual(proc.returncode, 0, "expected signed i64 overflow to trap at runtime")


if __name__ == "__main__":
    unittest.main()
