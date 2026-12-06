#!/usr/bin/env python3
"""Unit and replay tests for KOV-84 (N-05) Copy-and-Patch vs pure Kovar direct emit."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n05_copy_and_patch.run_n05_experiment import EXEC_TMP, run_correctness_and_stencil_safety_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "N-05"


class TestKov84N05CopyAndPatch(unittest.TestCase):
    def test_wx_machine_code_equivalence_and_patch_guards(self) -> None:
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP)) as td:
            rep = run_correctness_and_stencil_safety_suite(Path(td))
            self.assertTrue(rep["all_n05_gates_passed"])
            self.assertTrue(rep["wx_execution_equivalence_B_C_E"])

    def test_pilot_and_confirm_replay_and_honest_rejection(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)
        confirm_rec = json.loads((RUNS / "confirm-20261206-r1" / "experiment_record.json").read_text(encoding="utf-8"))
        self.assertEqual(confirm_rec["state"], "rejected")


if __name__ == "__main__":
    unittest.main()
