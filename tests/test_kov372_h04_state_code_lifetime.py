#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-372 (H-04) two-layer lifetime study (r1 + r2 zero-C++ fixtures)."""

from __future__ import annotations
import json

import json
from pathlib import Path
import unittest

from research.h04_state_code_lifetime.two_layer_lifetime_verifier import (
    verify_corrected_two_layer_protocol,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
H04_DIR = REPO_ROOT / "research" / "h04_state_code_lifetime"
H04_RUNS = REPO_ROOT / "research" / "runs" / "H-04"


class TestKov372H04StateCodeLifetime(unittest.TestCase):
    def test_zero_cpp_keel_kernel_and_two_layer_plus_diamond_scc_proofs(self) -> None:
        keel_src = (H04_DIR / "lifetime_scc_kernel.keel").read_text(encoding="utf-8")
        self.assertIn("package keelc_stage1", keel_src)
        proof = verify_corrected_two_layer_protocol()
        self.assertFalse(proof["buggy_cyclic_model_counterexample"]["state_destruction_started"])
        bfs = proof["corrected_two_layer_bfs"]
        self.assertTrue(bfs["proof_passed"])
        self.assertEqual(bfs["safety_violations"], [])
        self.assertEqual(bfs["liveness_violations"], [])
        self.assertTrue(proof["r2_diamond_scc_closure_chain_proof"]["proof_passed"])

    def test_r1_and_r2_pilot_and_confirm_replay_and_scc_granularity_memory_win(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
            ("pilot-20261206-r2", "descriptive_low_sample_only"),
            ("confirm-20261206-r2", "stable_confirm_eligible"),
        ):
            rdir = H04_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["H04-bg-tasks-plus-120reloads"]["A_epoch_bundle_rc"][
                "simultaneous_tree_peak_rss_kib"
            ]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        for confirm_name in ("confirm-20261204-r1", "confirm-20261206-r2"):
            confirm = json.loads((H04_RUNS / confirm_name / "analysis_summary.json").read_text(encoding="utf-8"))
            bg = confirm["paired_session_block_comparisons"]["H04-bg-tasks-plus-120reloads"]
            self.assertLess(
                bg["B_scc_code_unit_rc_vs_A_epoch_bundle_rc"]["simultaneous_tree_peak_rss_kib"]["median_delta_pct"],
                -50.0,
            )


if __name__ == "__main__":
    unittest.main()
