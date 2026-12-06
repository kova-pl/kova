#!/usr/bin/env python3
"""Unit and replay tests for KOV-746 (E0-ARG-R4) persist-before-use envelope WAL."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.arg_r4_envelope_fault_state.run_arg_r4_experiment import run_exhaustive_fault_model_and_injections
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-ARG-R4"


class TestKov746ArgR4EnvelopeFaultState(unittest.TestCase):
    def test_ten_crash_injections_and_async_counterexample(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rep = run_exhaustive_fault_model_and_injections(Path(td))
            self.assertTrue(rep["all_safety_invariants_passed"])
            self.assertEqual(rep["invariants"]["unpersisted_grant_executions"], 0)
            self.assertEqual(rep["invariants"]["double_granted_on_recovery"], 0)
            self.assertEqual(rep["invariants"]["parked_memory_zeroed_errors"], 0)

    def test_pilot_and_confirm_replay_and_fsync_speedup(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)

        confirm = json.loads((RUNS / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        cmp_cb = confirm["paired_session_block_comparisons"]["ARGR4-24subgrant-fsync-wal"][
            "C_coarse_envelope_wal_subgrant_vs_B_per_subgrant_sync_fsync"
        ]
        self.assertLessEqual(cmp_cb["wall_ms"]["median_delta_pct"], -50.0)


if __name__ == "__main__":
    unittest.main()
