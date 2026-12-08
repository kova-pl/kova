"""Verification suite for R10 / C10: Framework Collaboration Experiments F01-F05 & KOV-1202 Synthesis."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestExpR10FrameworkCollab(unittest.TestCase):
    def test_keel_source_purity_and_diagnostics_e0990_e0994(self) -> None:
        keel_src = (REPO_ROOT / "stage1" / "framework_collab_contracts.keel").read_text(encoding="utf-8")
        self.assertNotIn("+" + "+", keel_src)
        for code in ("990", "991", "992", "993", "994"):
            self.assertIn(code, keel_src)

    def test_f01_to_f05_decision_matrix_zero_class_c_burden(self) -> None:
        data = json.loads(
            (REPO_ROOT / "contracts" / "framework-collab" / "f01-f05-decision-matrix.v1.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["contract_id"], "C10")
        self.assertEqual(len(data["experiments"]), 5)
        for key, exp in data["experiments"].items():
            self.assertEqual(exp["non_local_class_C_burden"], 0.0, key)
            self.assertTrue(exp["diag"].startswith("E099"), key)

    def test_cpp_loc_guard_unchanged(self) -> None:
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
