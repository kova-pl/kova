#!/usr/bin/env python3
"""Unit and replay tests for KOV-384 (R-27) link action cache & minimal materialization."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r27_link_action_lazy_materialize.run_r27_experiment import run_12_mutation_and_security_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-27"


class TestKov384R27LinkActionLazyMaterialize(unittest.TestCase):
    def test_11_mutations_and_manifest_security_gates(self) -> None:
        rep = run_12_mutation_and_security_suite()
        self.assertTrue(rep["all_r27_security_gates_passed"])
        self.assertEqual(rep["missed_link_invalidation_count"], 0)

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
