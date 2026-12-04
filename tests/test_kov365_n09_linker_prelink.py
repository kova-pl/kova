#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-365 (N-09) 512-object linker scaling & `ld -r` prelink study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
N09_DIR = REPO_ROOT / "research" / "n09_linker_prelink"
N09_RUNS = REPO_ROOT / "research" / "runs" / "N-09"


class TestKov365N09LinkerPrelink(unittest.TestCase):
    def test_pilot_and_confirm_replay_and_prelink_speedup(self) -> None:
        rep = json.loads((N09_DIR / "linker_scaling_report.json").read_text(encoding="utf-8"))
        self.assertLess(rep["median_wall_ms"]["C_cached_pkg_ld_r_plus_gold"], 50.0)

        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = N09_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["N09-16pkg-512fns-edit1-incremental-link"][
                "A_ld_bfd_512_loose_objs"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((N09_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        c_wall = confirm["paired_session_block_comparisons"]["N09-16pkg-512fns-edit1-incremental-link"][
            "C_cached_pkg_ld_r_plus_gold_vs_A_ld_bfd_512_loose_objs"
        ]["wall_ms"]["median_delta_pct"]
        self.assertLessEqual(c_wall, -40.0)


if __name__ == "__main__":
    unittest.main()
