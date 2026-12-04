#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-357 (F-10) function-level cache & Early Cutoff study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.f10_function_cache_cutoff.run_f10_experiment import run_stage_a_cache_and_cutoff_oracle
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
F10_RUNS = REPO_ROOT / "research" / "runs" / "F-10"


class TestKov357F10FunctionCache(unittest.TestCase):
    def test_six_cache_and_early_cutoff_invariants(self) -> None:
        cache_base = Path.home() / ".cache"
        cache_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache_base) as td:
            rep = run_stage_a_cache_and_cutoff_oracle(Path(td))
            self.assertTrue(rep["all_f10_gates_passed"])
            self.assertEqual(rep["false_cache_hits"], 0)
            self.assertEqual(rep["G1_cross_worktree_recompiles"], 0)
            self.assertEqual(rep["G2_private_body_edit_recompiles"], 1)
            self.assertEqual(rep["G3_abi_change_recompiles_callee_plus_4callers"], 5)
            self.assertEqual(rep["G4_comment_shift_early_cutoff_recompiles"], 0)

    def test_r1_and_r2_replays_and_honest_threshold_check(self) -> None:
        for run_name in ("pilot-20261204-r1", "confirm-20261204-r1", "pilot-20261204-r2", "confirm-20261204-r2"):
            rdir = F10_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)

        r2_rec = json.loads((F10_RUNS / "confirm-20261204-r2" / "experiment_record.json").read_text(encoding="utf-8"))
        r2_sum = json.loads((F10_RUNS / "confirm-20261204-r2" / "analysis_summary.json").read_text(encoding="utf-8"))
        c_delta = r2_sum["paired_session_block_comparisons"]["F10-128fns-single-private-body-edit"][
            "C_package_compact_fn_table_cutoff_vs_A_coarse_8shard_cgu_cache"
        ]["wall_ms"]["median_delta_pct"]
        self.assertLess(c_delta, -65.0)
        self.assertEqual(r2_rec["state"], "inconclusive")


if __name__ == "__main__":
    unittest.main()
