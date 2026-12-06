#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-385 (R-28) CI cache trust domains & promotion study (r1 + r2 zero-C++)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r28_ci_trust_promotion.run_r28_experiment import run_security_and_fault_suite


REPO_ROOT = Path(__file__).resolve().parents[1]
R28_DIR = REPO_ROOT / "research" / "r28_ci_trust_promotion"
R28_RUNS = REPO_ROOT / "research" / "runs" / "R-28"


class TestKov385R28CiTrustPromotion(unittest.TestCase):
    def test_zero_cpp_keel_kernel_and_adversarial_acl_cas_fence_recovery(self) -> None:
        keel_src = (R28_DIR / "trust_domain_kernel.keel").read_text(encoding="utf-8")
        self.assertIn("package keelc_stage1", keel_src)
        runner_src = (R28_DIR / "run_r28_experiment.py").read_text(encoding="utf-8")
        self.assertNotIn("clang++", runner_src)

        with tempfile.TemporaryDirectory() as td:
            sec = run_security_and_fault_suite(Path(td))
            self.assertTrue(sec["all_security_and_fault_gates_passed"])
            self.assertEqual(sec["untrusted_writes_in_trusted_domain"], 0)
            self.assertEqual(
                sec["S2_quarantine_poison_isolation_and_promotion_block"]["quarantine_promote_error"],
                "QUARANTINE_PROMOTION_FORBIDDEN",
            )
            self.assertEqual(
                sec["S6_mid_promotion_crash_atomic_rollback_and_idempotent_retry"]["dangling_actions"],
                0,
            )
            self.assertEqual(
                sec["S7_compromised_signing_key_revocation_enforced"]["error_code"],
                "SIGNING_KEY_REVOKED",
            )
            self.assertEqual(
                sec["S9_concurrent_supervisor_cas_generation_fence"]["error_code"],
                "CAS_GENERATION_CONFLICT",
            )

    def test_r1_and_r2_pilot_and_confirm_replay_and_promotion_thresholds(self) -> None:
        saved_sec = json.loads((R28_DIR / "security_and_fault_report.json").read_text(encoding="utf-8"))
        self.assertTrue(saved_sec["all_security_and_fault_gates_passed"])
        self.assertTrue(saved_sec["S9_concurrent_supervisor_cas_generation_fence"]["passed"])

        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
            ("pilot-20261206-r2", "descriptive_low_sample_only"),
            ("confirm-20261206-r2", "stable_confirm_eligible"),
        ):
            rdir = R28_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["R28-ci-check-and-merge-promote-8cgu"][
                "A_post_merge_double_compile"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        for confirm_name in ("confirm-20261204-r1", "confirm-20261206-r2"):
            confirm = json.loads((R28_RUNS / confirm_name / "analysis_summary.json").read_text(encoding="utf-8"))
            cmps = confirm["paired_session_block_comparisons"]["R28-ci-check-and-merge-promote-8cgu"]
            self.assertLessEqual(
                cmps["C_attested_staging_atomic_promote_vs_A_post_merge_double_compile"]["wall_ms"]["median_delta_pct"],
                -35.0,
            )
            self.assertLessEqual(
                cmps["D_fork_quarantine_clean_merge_rebuild_vs_A_post_merge_double_compile"]["wall_ms"]["median_delta_pct"],
                10.0,
            )


if __name__ == "__main__":
    unittest.main()
