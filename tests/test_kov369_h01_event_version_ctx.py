#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-369 (H-01) event version context study (r1 + r2 zero-C++ C11)."""

from __future__ import annotations
import json

import json
from pathlib import Path
import unittest

from research.h01_event_version_ctx.event_epoch_model import run_barrier_and_reentrancy_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
H01_DIR = REPO_ROOT / "research" / "h01_event_version_ctx"
H01_RUNS = REPO_ROOT / "research" / "runs" / "H-01"


class TestKov369H01EventVersionCtx(unittest.TestCase):
    def test_zero_cpp_keel_kernel_and_barrier_reentrancy_multihop_oracle(self) -> None:
        keel_src = (H01_DIR / "event_epoch_kernel.keel").read_text(encoding="utf-8")
        self.assertIn("package keelc_stage1", keel_src)
        bench_py = (H01_DIR / "native_dispatch_bench.py").read_text(encoding="utf-8")
        self.assertNotIn("clang++", bench_py)
        self.assertNotIn("#include", bench_py)
        self.assertIn("callee.ll", bench_py)

        res = run_barrier_and_reentrancy_suite()
        self.assertEqual(
            res["passing_candidates"],
            ["A_explicit_dev_ctx", "B_tls_with_raii_save_restore", "C_explicit_ctx_pinned_table_ptr"],
        )
        self.assertIn("X_mutable_global_slots_unpinned", res["vetoed_negative_controls"])
        self.assertIn("Y_tls_missing_worker_hop_restore", res["vetoed_negative_controls"])
        self.assertTrue(res["r2_multihop_task_chain"]["r2_multihop_task_chain_consistent"])

    def test_r1_and_r2_pilot_and_confirm_replay_and_explicit_ctx_beats_tls(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
            ("pilot-20261206-r2", "descriptive_low_sample_only"),
            ("confirm-20261206-r2", "stable_confirm_eligible"),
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

        for confirm_name in ("confirm-20261204-r1", "confirm-20261206-r2"):
            confirm = json.loads((H01_RUNS / confirm_name / "analysis_summary.json").read_text(encoding="utf-8"))
            o2 = confirm["paired_session_block_comparisons"]["H01-release-o2-4m-calls"]
            self.assertGreater(o2["B_tls_raii_context_vs_A_explicit_dev_ctx"]["wall_ms"]["median_delta_pct"], 10.0)
            self.assertLessEqual(o2["C_explicit_ctx_pinned_table_vs_A_explicit_dev_ctx"]["wall_ms"]["median_delta_pct"], 2.0)


if __name__ == "__main__":
    unittest.main()
