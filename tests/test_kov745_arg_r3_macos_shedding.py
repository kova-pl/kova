#!/usr/bin/env python3
"""Unit and replay tests for KOV-745 (E0-ARG-R3) load shedding and warm-path study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.arg_r3_macos_shedding.run_arg_r3_experiment import measure_warm_path_uds_overhead
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-ARG-R3"


class TestKov745ArgR3MacosShedding(unittest.TestCase):
    def test_warm_path_uds_batch_and_capability_contract(self) -> None:
        rep = measure_warm_path_uds_overhead()
        self.assertTrue(rep["zero_per_fn_sync_fsync"])
        self.assertLess(rep["reused_batch16_median_us"], rep["cold_connect_median_us"])

    def test_pilot_and_confirm_replay_and_honest_gap(self) -> None:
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
