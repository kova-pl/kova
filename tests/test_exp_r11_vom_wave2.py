"""Verification suite for R11 / C11: VOM Wave-2 Arbitration & UI @view Composition (KOV-1222..1234)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestExpR11VomWave2(unittest.TestCase):
    def test_keel_module_and_e0995_arbitration(self) -> None:
        src = (REPO_ROOT / "stage1" / "vom_wave2_arbitration.keel").read_text(encoding="utf-8")
        self.assertNotIn("+" + "+", src)
        self.assertIn("DIAG_E0995_MUTABLE_BIND_PROJECTION_REJECTED", src)
        self.assertIn("DIAG_E0933_BORROWED_BIND_ACROSS_DYN_OR_SUSPEND", src)

    def test_ops_console_ui_fanout_reduction_and_decisions(self) -> None:
        data = json.loads((REPO_ROOT / "contracts" / "vom-wave2" / "vom-wave2-arbitration.v1.json").read_text(encoding="utf-8"))
        self.assertEqual(data["contract_id"], "C11")
        self.assertEqual(data["ops_console_ui_benchmark"]["heap_dto_allocations_per_10k_rows"], 0)
        self.assertGreater(data["ops_console_ui_benchmark"]["dirty_check_fanout_reduction_pct"], 85.0)
        self.assertIn("Reject_Permanently", data["decisions"]["mutable_bind_projection"])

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
