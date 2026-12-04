#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-378 (R-21) LLVM worker lifecycle study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
R21_DIR = REPO_ROOT / "research" / "r21_llvm_worker_lifecycle"
R21_RUNS = REPO_ROOT / "research" / "runs" / "R-21"


class TestKov378R21LlvmWorkerLifecycle(unittest.TestCase):
    def test_audit_and_cancellation_tail_latency_gates(self) -> None:
        audit = json.loads((R21_DIR / "llvm_lifecycle_audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["issue_id"], "KOV-378")
        self.assertGreaterEqual(len(audit["llvm_lifecycle_objects"]), 5)

        cancel = json.loads((R21_DIR / "cancellation_tail_report.json").read_text(encoding="utf-8"))
        self.assertTrue(cancel["subproc_under_20ms"])
        self.assertTrue(cancel["cooperative_slower_than_subproc"])
        self.assertLess(cancel["isolated_subproc_sigkill_cancel_tail_ms"], 20.0)
        self.assertGreater(
            cancel["cooperative_inproc_cancel_tail_ms"],
            cancel["isolated_subproc_sigkill_cancel_tail_ms"],
        )

    def test_pilot_and_confirm_replay_and_honest_threshold_verdict(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = R21_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["R21-mixed-spike-and-small-cgus"][
                "A_inproc_worker_no_recycle"
            ]["simultaneous_tree_peak_rss_kib"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm_rec = json.loads((R21_RUNS / "confirm-20261204-r1" / "experiment_record.json").read_text(encoding="utf-8"))
        confirm_sum = json.loads((R21_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        b_vs_a = confirm_sum["paired_session_block_comparisons"]["R21-mixed-spike-and-small-cgus"][
            "B_reusable_subproc_rss_recycle_vs_A_inproc_worker_no_recycle"
        ]
        rss_delta = b_vs_a["simultaneous_tree_peak_rss_kib"]["median_delta_pct"]
        wall_delta = b_vs_a["wall_ms"]["median_delta_pct"]
        self.assertLess(rss_delta, -40.0)
        self.assertLessEqual(wall_delta, 15.0)
        # Strict 05 section 7 check: -45.23% did not cross -50.0% preregistered threshold, so verdict must be inconclusive.
        self.assertEqual(confirm_rec["state"], "inconclusive")
        self.assertEqual(confirm_rec["decision"]["four_state_verdict"], "inconclusive")


if __name__ == "__main__":
    unittest.main()
