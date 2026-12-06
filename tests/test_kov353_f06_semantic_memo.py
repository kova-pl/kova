#!/usr/bin/env python3
"""Unit and deterministic replay tests for KOV-353 (F-06) semantic memo eviction."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.f06_semantic_memo_eviction.run_f06_experiment import run_fault_and_pin_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
F06_DIR = REPO_ROOT / "research" / "f06_semantic_memo_eviction"
F06_RUNS = REPO_ROOT / "research" / "runs" / "F-06"


class TestKov353F06SemanticMemoEviction(unittest.TestCase):
    def test_pure_kovar_kernel_and_fault_gates(self) -> None:
        keel_src = (F06_DIR / "semantic_memo_policy.keel").read_text(encoding="utf-8")
        self.assertIn("fn memo_gdsf_priority_scaled(", keel_src)
        fault = run_fault_and_pin_suite()
        self.assertTrue(fault["all_fault_gates_passed"])
        self.assertEqual(fault["F1_active_pin_immunity"]["uaf_or_pin_violations"], 0)

    def test_pilot_and_confirm_schema_and_holdout_gain(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261206-r1", "descriptive_low_sample_only"),
            ("confirm-20261206-r1", "stable_confirm_eligible"),
        ):
            rdir = F06_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["F06-holdout-lsp-low-96kib"]["B_byte_lru_pinned"]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((F06_RUNS / "confirm-20261206-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        cmp_cb = confirm["paired_session_block_comparisons"]["F06-holdout-lsp-low-96kib"][
            "C_cost_frequency_gdsf_vs_B_byte_lru_pinned"
        ]
        self.assertLessEqual(cmp_cb["wall_ms"]["median_delta_pct"], -10.0)


if __name__ == "__main__":
    unittest.main()
