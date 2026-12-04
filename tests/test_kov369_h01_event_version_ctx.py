#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-369 (H-01) event version context study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.h01_event_version_ctx.event_epoch_model import run_barrier_and_reentrancy_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
H01_RUNS = REPO_ROOT / "research" / "runs" / "H-01"


class TestKov369H01EventVersionCtx(unittest.TestCase):
    def test_barrier_reentrancy_and_worker_hop_oracle(self) -> None:
        res = run_barrier_and_reentrancy_suite()
        self.assertEqual(
            res["passing_candidates"],
            ["A_explicit_dev_ctx", "B_tls_with_raii_save_restore", "C_explicit_ctx_pinned_table_ptr"],
        )
        self.assertIn("X_mutable_global_slots_unpinned", res["vetoed_negative_controls"])
        self.assertIn("Y_tls_missing_worker_hop_restore", res["vetoed_negative_controls"])

    def test_pilot_and_confirm_replay_and_explicit_ctx_beats_tls(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = H01_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["H01-debug-o0-2m-calls"]["A_explicit_dev_ctx"]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((H01_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        o2 = confirm["paired_session_block_comparisons"]["H01-release-o2-4m-calls"]
        self.assertGreater(o2["B_tls_raii_context_vs_A_explicit_dev_ctx"]["wall_ms"]["median_delta_pct"], 20.0)
        self.assertLess(o2["C_explicit_ctx_pinned_table_vs_A_explicit_dev_ctx"]["wall_ms"]["median_delta_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
