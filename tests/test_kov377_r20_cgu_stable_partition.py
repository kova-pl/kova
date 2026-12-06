#!/usr/bin/env python3
"""Unit and replay tests for KOV-377 (R-20) CGU stable partitioning."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r20_cgu_stable_partition.run_r20_experiment import run_100_edit_churn_and_quality_audit

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-20"


class TestKov377R20CguStablePartition(unittest.TestCase):
    def test_100_edit_churn_and_partition_version_key(self) -> None:
        with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
            rep = run_100_edit_churn_and_quality_audit(Path(td))
            self.assertTrue(rep["all_r20_gates_passed"])
            self.assertTrue(rep["partition_version_in_action_key_verified"])

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)


if __name__ == "__main__":
    unittest.main()
