#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-361 (N-04) local regalloc study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
N04_DIR = REPO_ROOT / "research" / "n04_local_regalloc"
N04_RUNS = REPO_ROOT / "research" / "runs" / "N-04"


class TestKov361N04LocalRegalloc(unittest.TestCase):
    def test_checksum_parity_and_submillisecond_native_codegen(self) -> None:
        rep = json.loads((N04_DIR / "regalloc_tradeoff_report.json").read_text(encoding="utf-8"))
        checksums = {rep[k]["verified_checksum"] for k in rep}
        self.assertEqual(len(checksums), 1)
        self.assertLess(rep["B_bounded_block_local_regcache"]["median_codegen_ms_800fns"], 2.0)
        self.assertLess(
            rep["B_bounded_block_local_regcache"]["emitted_code_bytes_800fns"],
            rep["A_all_stack_slots"]["emitted_code_bytes_800fns"],
        )
        self.assertLess(
            rep["C_linear_scan_live_intervals"]["emitted_code_bytes_800fns"],
            rep["B_bounded_block_local_regcache"]["emitted_code_bytes_800fns"],
        )

    def test_pilot_and_confirm_replay_and_honest_verdict(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = N04_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["N04-debug-800fns-compile-and-test-exec"][
                "A_all_stack_slots"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm_rec = json.loads((N04_RUNS / "confirm-20261204-r1" / "experiment_record.json").read_text(encoding="utf-8"))
        confirm_sum = json.loads((N04_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        cmps = confirm_sum["paired_session_block_comparisons"]["N04-debug-800fns-compile-and-test-exec"]
        self.assertLess(cmps["B_bounded_block_local_regcache_vs_A_all_stack_slots"]["wall_ms"]["median_delta_pct"], -15.0)
        self.assertLess(
            cmps["C_linear_scan_live_intervals_vs_A_all_stack_slots"]["scratch_allocated_bytes"]["median_delta_pct"],
            -40.0,
        )
        self.assertEqual(confirm_rec["state"], "inconclusive")


if __name__ == "__main__":
    unittest.main()
