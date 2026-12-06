#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-378 (R-21) LLVM worker lifecycle study (r1 inconclusive + r2 adopted zero-C++)."""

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
    def test_zero_cpp_keel_kernel_and_cancellation_tail_latency_gates(self) -> None:
        keel_src = (R21_DIR / "worker_lifecycle_kernel.keel").read_text(encoding="utf-8")
        self.assertIn("package keelc_stage1", keel_src)
        runner_src = (R21_DIR / "run_r21_experiment.py").read_text(encoding="utf-8")
        self.assertNotIn("clang++", runner_src)
        self.assertNotIn("#include", runner_src)
        self.assertIn("r21_worker.py", runner_src)

        audit = json.loads((R21_DIR / "llvm_lifecycle_audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["issue_id"], "KOV-378")
        self.assertGreaterEqual(len(audit["llvm_lifecycle_objects"]), 5)

        cancel = json.loads((R21_DIR / "cancellation_tail_report.json").read_text(encoding="utf-8"))
        self.assertTrue(cancel["subproc_under_20ms"])
        self.assertTrue(cancel["cooperative_slower_than_subproc"])
        self.assertTrue(cancel["zero_c_cpp_llvm23_worker_verified"])
        self.assertLess(cancel["isolated_subproc_sigkill_cancel_tail_ms"], 20.0)

    def test_r1_honest_inconclusive_preserved_and_r2_persistent_daemon_adopted(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
            ("pilot-20261206-r2", "descriptive_low_sample_only"),
            ("confirm-20261206-r2", "stable_confirm_eligible"),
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

        # Verify r1 remains honestly recorded as inconclusive (-45.23% < 50% threshold)
        r1_rec = json.loads((R21_RUNS / "confirm-20261204-r1" / "experiment_record.json").read_text(encoding="utf-8"))
        self.assertEqual(r1_rec["state"], "inconclusive")

        # Verify r2 persistent cross-event daemon fixture crosses -50.0% and is adopted
        r2_rec = json.loads((R21_RUNS / "confirm-20261206-r2" / "experiment_record.json").read_text(encoding="utf-8"))
        r2_sum = json.loads((R21_RUNS / "confirm-20261206-r2" / "analysis_summary.json").read_text(encoding="utf-8"))
        b_vs_a_r2 = r2_sum["paired_session_block_comparisons"]["R21-mixed-spike-and-small-cgus"][
            "B_reusable_subproc_rss_recycle_vs_A_inproc_worker_no_recycle"
        ]
        self.assertLessEqual(b_vs_a_r2["simultaneous_tree_peak_rss_kib"]["median_delta_pct"], -50.0)
        self.assertLessEqual(b_vs_a_r2["wall_ms"]["median_delta_pct"], 15.0)
        self.assertEqual(r2_rec["state"], "adopted")


if __name__ == "__main__":
    unittest.main()
