#!/usr/bin/env python3
"""Unit and replay tests for KOV-373 (H-05) restricted IR checkpoint vs OSR."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.h05_checkpoint_osr_ir.run_h05_osr_experiment import run_program_point_enumeration_and_counterexample
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-H05-OSR"


class TestKov373H05CheckpointOsr(unittest.TestCase):
    def test_swapped_frame_counterexample_and_40_program_points(self) -> None:
        rep = run_program_point_enumeration_and_counterexample()
        self.assertTrue(rep["all_h05_ir_gates_passed"])
        self.assertEqual(rep["half_migrated_states"], 0)

    def test_pilot_and_confirm_replay_and_osr_rejection(self) -> None:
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
