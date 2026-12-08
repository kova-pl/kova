"""Verification suite for R12 / C12: Z3 Static Affine Interval Prover, KovarNextWaveV2 Bridge & Modality Leak Circuit."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from tools.fv_verify.affine_interval_prover import prove_affine_stride_disjointness
from tools.fv_verify.next_wave_v2_bridge import verify_next_wave_v2_obligations

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestExpR12StaticIntervalLean4V2(unittest.TestCase):
    def test_z3_proves_valid_strided_partition_and_refutes_overlap_with_d3_hint(self) -> None:
        ok = prove_affine_stride_disjointness(
            worker_count=8, stride=64, width=64, base_offset=0, total_len=512
        )
        self.assertTrue(ok["proved"], ok)
        self.assertEqual(ok["evidence_kind"], "z3_qf_lia_unsat")

        overlap = prove_affine_stride_disjointness(
            worker_count=4, stride=32, width=48, base_offset=0, total_len=256
        )
        self.assertFalse(overlap["proved"])
        self.assertEqual(overlap["diag_code"], "E0996")
        self.assertIn("both write element", overlap["counterexample"])
        self.assertIn("partition_mut", overlap["verified_minimal_repair_hint"])

        non_affine = prove_affine_stride_disjointness(
            worker_count=4, stride=32, width=32, base_offset=0, total_len=128, is_affine_index=False
        )
        self.assertFalse(non_affine["proved"])
        self.assertEqual(non_affine["diag_code"], "E0996")

    def test_next_wave_v2_lean_and_z3_bridge(self) -> None:
        res = verify_next_wave_v2_obligations()
        self.assertTrue(res["zero_sorry_and_custom_axioms"])
        self.assertTrue(res["z3_smt_discharged"])
        self.assertIn(res["evidence_kind"], ("smt_verdict", "kernel_checked"))

    def test_pure_keel_modules_and_cpp_loc_guard(self) -> None:
        for rel in ("stage1/static_affine_disjoint.keel", "rt/obs/modality_leak_attribution.keel"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("+" + "+", txt, rel)
        proc = subprocess.run(
            ["python3", "scripts/check_cpp_loc_guard.py"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["cpp_loc"], 1718)


if __name__ == "__main__":
    unittest.main()
