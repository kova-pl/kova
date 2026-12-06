#!/usr/bin/env python3
"""Unit and replay tests for KOV-371 (H-03) StateSchema v1 migration."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.h03_state_schema_migration.run_h03_schema_experiment import run_120_case_schema_and_fault_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-H03-SCHEMA"


class TestKov371H03StateSchema(unittest.TestCase):
    def test_ms_to_sec_counterexample_and_120_cases(self) -> None:
        rep = run_120_case_schema_and_fault_suite()
        self.assertTrue(rep["all_h03_gates_passed"])
        self.assertEqual(rep["positive_cases_passed"], 60)
        self.assertEqual(rep["negative_cases_rejected_cleanly"], 60)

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
