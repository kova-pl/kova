#!/usr/bin/env python3
"""Unit and replay tests for KOV-356 (F-09) hermetic comptime closure."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.f09_hermetic_comptime.run_f09_experiment import run_closure_mutation_audit
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
F09_RUNS = REPO_ROOT / "research" / "runs" / "F-09"


class TestKov356F09HermeticComptime(unittest.TestCase):
    def test_zero_missed_dependencies_and_negative_rejections(self) -> None:
        audit = run_closure_mutation_audit()
        self.assertTrue(audit["all_closure_and_negative_gates_passed"])
        self.assertEqual(audit["missed_dependency_false_hits"], 0)

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = F09_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)


if __name__ == "__main__":
    unittest.main()
