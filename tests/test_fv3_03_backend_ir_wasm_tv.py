#!/usr/bin/env python3
"""Unit & Lean 4.14.0 kernel verification suite for FV3-03 (KOV-908)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.fv_verify.backend_ir_wasm_tv import verify_abs_diff_artifacts, verify_three_way_backend_equivalence
from tools.fv_verify.compiler import find_keelc


class TestFv3BackendIrWasmTv(unittest.TestCase):
    def test_three_way_hir_llvm_ir_and_binary_wasm32_equivalent(self) -> None:
        res = verify_three_way_backend_equivalence(scenario="valid")
        self.assertTrue(res["accepted"], res)
        self.assertEqual(res["evidence_kind"], "smt_verdict")
        self.assertTrue(res["lean4_kernel_replay"]["accepted"])
        self.assertGreater(res["wasm_binary_bytes"], 20)

    def test_compiler_emitted_llvm_and_wasm_match_wrapping_abs_diff(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        compiler = find_keelc(repo)
        with tempfile.TemporaryDirectory(prefix="keel-fv-backend-") as directory:
            work = Path(directory)
            source = work / "abs_diff.keel"
            source.write_text("""
@export(symbol: "abs_diff_wrapping")
fn abs_diff_wrapping(a: i64, b: i64) -> i64 {
    return if a < b { b.wrapping_sub(a) } else { a.wrapping_sub(b) }
}
fn main() -> i64 { return 0 }
""", encoding="utf-8")
            artifact = work / "abs_diff.wasm"
            result = subprocess.run(
                [str(compiler), "build", str(source), "--target=wasm32-unknown-unknown",
                 "--emit-llvm", "--verify-llvm", "-O2", "-o", str(artifact)],
                cwd=work, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            proof = verify_abs_diff_artifacts(result.stdout, artifact.read_bytes())
            self.assertTrue(proof["accepted"], proof)
            self.assertEqual(proof["evidence_kind"], "smt_verdict")

    def test_llvm_nsw_poison_and_wasm_stack_miscompilations_caught(self) -> None:
        p = verify_three_way_backend_equivalence(scenario="llvm_bogus_sub_nsw_poison")
        self.assertFalse(p["accepted"])
        self.assertTrue(p["counterexample"]["llvm_poison"])

        rev = verify_three_way_backend_equivalence(scenario="wasm_reversed_stack_operands")
        self.assertFalse(rev["accepted"])
        self.assertNotEqual(rev["counterexample"]["hir_val"], rev["counterexample"]["wasm_val"])

        ult = verify_three_way_backend_equivalence(scenario="wasm_unsigned_lt_u_bug")
        self.assertFalse(ult["accepted"])
        self.assertNotEqual(ult["counterexample"]["hir_val"], ult["counterexample"]["wasm_val"])


if __name__ == "__main__":
    unittest.main()
