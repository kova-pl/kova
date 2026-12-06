#!/usr/bin/env python3
"""Unit and replay tests for KOV-355 (F-08) global resource governor."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.f08_global_resource_governor.run_f08_experiment import run_eight_scenario_audit
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
F08_RUNS = REPO_ROOT / "research" / "runs" / "F-08"


class TestKov355F08GlobalResourceGovernor(unittest.TestCase):
    def test_eight_scenarios_and_invariants(self) -> None:
        audit = run_eight_scenario_audit()
        self.assertTrue(audit["all_eight_scenarios_verified"])
        self.assertEqual(audit["invariants"]["budget_conservation_violations"], 0)
        self.assertEqual(audit["invariants"]["parent_child_wait_cycles"], 0)

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = F08_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)


if __name__ == "__main__":
    unittest.main()
