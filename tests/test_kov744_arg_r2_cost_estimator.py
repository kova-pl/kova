#!/usr/bin/env python3
"""Unit and replay tests for KOV-744 (E0-ARG-R2) cost estimator."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.arg_r2_cost_estimator.run_arg_r2_experiment import run_profile_integrity_and_holdout_audit
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-ARG-R2"


class TestKov744ArgR2CostEstimator(unittest.TestCase):
    def test_non_convex_bundle_and_epoch_fallback(self) -> None:
        audit = run_profile_integrity_and_holdout_audit()
        self.assertTrue(audit["all_integrity_gates_passed"])
        self.assertTrue(audit["non_convex_synthesis_rejected"])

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
