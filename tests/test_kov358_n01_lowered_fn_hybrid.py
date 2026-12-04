#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-358 (N-01) LoweredFunction & hybrid routing study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n01_lowered_fn_hybrid.run_n01_experiment import (
    HybridRoutingError,
    route_function_backend,
    run_stage_a_hybrid_and_cleanup_oracle,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
N01_RUNS = REPO_ROOT / "research" / "runs" / "N-01"


class TestKov358N01LoweredFnHybrid(unittest.TestCase):
    def test_live_hybrid_cleanup_evacuate_and_fail_closed_guard(self) -> None:
        with self.assertRaises(HybridRoutingError):
            route_function_backend("pkg::buggy", {"scalar_cfg"}, inject_native_bug=True)

        cache_base = Path.home() / ".cache"
        cache_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache_base) as td:
            rep = run_stage_a_hybrid_and_cleanup_oracle(Path(td))
            self.assertTrue(rep["all_n01_gates_passed"])
            self.assertEqual(rep["runtime_verification"]["hybrid_coro_to_native"], 142)
            self.assertEqual(rep["runtime_verification"]["lifo_normal"], [20, 10])
            self.assertEqual(rep["runtime_verification"]["lifo_errdefer"], [22, 10])

    def test_pilot_and_confirm_replay_and_hybrid_speedup(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = N01_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["N01-40fns-90native-10coro-hybrid-build"][
                "A_all_llvm_o0_baseline"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((N01_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        b_wall = confirm["paired_session_block_comparisons"]["N01-40fns-90native-10coro-hybrid-build"][
            "B_hybrid_90native_10llvm_vs_A_all_llvm_o0_baseline"
        ]["wall_ms"]["median_delta_pct"]
        self.assertLessEqual(b_wall, -35.0)


if __name__ == "__main__":
    unittest.main()
