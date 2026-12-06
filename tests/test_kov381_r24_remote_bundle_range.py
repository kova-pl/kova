#!/usr/bin/env python3
"""Unit and replay tests for KOV-381 (R-24) remote bundle & HTTP Range study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r24_remote_bundle_range.run_r24_experiment import run_bundle_fault_and_amplification_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-24"


class TestKov381R24RemoteBundleRange(unittest.TestCase):
    def test_oob_overlap_and_member_isolation(self) -> None:
        rep = run_bundle_fault_and_amplification_suite()
        self.assertTrue(rep["all_r24_fault_gates_passed"])
        self.assertLessEqual(rep["locality_10pct_wire_to_useful_amplification"], 4.0)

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
