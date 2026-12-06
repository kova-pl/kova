#!/usr/bin/env python3
"""Unit and replay tests for KOV-382 (R-25) cache admission & fairness."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r25_cache_admission_fairness.run_r25_experiment import run_safety_and_simulator_calibration

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-25"


class TestKov382R25CacheAdmissionFairness(unittest.TestCase):
    def test_pin_safety_and_tenant_isolation(self) -> None:
        rep = run_safety_and_simulator_calibration()
        self.assertTrue(rep["all_r25_safety_gates_passed"])
        self.assertEqual(rep["active_lease_evictions"], 0)
        self.assertEqual(rep["cross_tenant_existence_leaks"], 0)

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
