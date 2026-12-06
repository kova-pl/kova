#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-300 (E04 / F-05) Packed CAS study (r1 + r2 zero-C++ fixtures)."""

from __future__ import annotations
import json

import json
from pathlib import Path
import unittest

from research.f05_packed_cas.run_f05_experiment import run_f05_fault_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
F05_DIR = REPO_ROOT / "research" / "f05_packed_cas"
F05_RUNS = REPO_ROOT / "research" / "runs" / "F-05"


class TestKov300F05PackedCas(unittest.TestCase):
    def test_zero_cpp_keel_kernel_and_stage_a_fault_gates(self) -> None:
        keel_src = (F05_DIR / "packed_cas_kernel.keel").read_text(encoding="utf-8")
        self.assertIn("package keelc_stage1", keel_src)
        self.assertIn("pub fn decide_f05_artifact_storage", keel_src)
        res = run_f05_fault_suite()
        self.assertTrue(res["all_passed"], f"Fault gate failed: {res}")
        self.assertTrue(res["r2_async_gc_zpack_zero_hot_stall_verified"])

    def test_r1_and_r2_pilot_confirm_replay_and_async_gc_zpack_tradeoff(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
            ("pilot-20261206-r2", "descriptive_low_sample_only"),
            ("confirm-20261206-r2", "stable_confirm_eligible"),
        ):
            rdir = F05_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["C3-f05-mixed-3wt"]["A_loose_cas_hardlink"][
                "scratch_allocated_bytes"
            ]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm_r2 = json.loads((F05_RUNS / "confirm-20261206-r2" / "analysis_summary.json").read_text(encoding="utf-8"))
        c3 = confirm_r2["paired_session_block_comparisons"]["C3-f05-mixed-3wt"]
        f_vs_a = c3["F_hybrid_async_gc_zpack_vs_A_loose_cas_hardlink"]
        self.assertLess(f_vs_a["scratch_allocated_bytes"]["median_delta_pct"], -40.0)
        self.assertLessEqual(f_vs_a["wall_ms"]["median_delta_pct"], 20.0)
        self.assertGreater(
            c3["E_full_zpack_all_blobs_vs_A_loose_cas_hardlink"]["os_read_write_bytes"]["median_delta_pct"],
            100.0,
        )


if __name__ == "__main__":
    unittest.main()
