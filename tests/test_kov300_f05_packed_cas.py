#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-300 (E04 / F-05) Packed CAS study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.f05_packed_cas.run_f05_experiment import run_f05_fault_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
F05_RUNS = REPO_ROOT / "research" / "runs" / "F-05"


class TestKov300F05PackedCas(unittest.TestCase):
    def test_stage_a_pack_corruption_and_open_reader_gc_gates(self) -> None:
        res = run_f05_fault_suite()
        self.assertTrue(res["all_passed"], f"Fault gate failed: {res}")

    def test_pilot_and_confirm_replay_and_hybrid_vs_full_pack_tradeoff(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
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

        confirm = json.loads((F05_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        c3 = confirm["paired_session_block_comparisons"]["C3-f05-mixed-3wt"]
        # Hybrid zpack reduces disk allocation by >40%, while full zpack of .o regresses disk & IO across 3 worktrees.
        self.assertLess(
            c3["C_hybrid_zpack_meta_loose_obj_vs_A_loose_cas_hardlink"]["scratch_allocated_bytes"]["median_delta_pct"],
            -40.0,
        )
        self.assertGreater(
            c3["E_full_zpack_all_blobs_vs_A_loose_cas_hardlink"]["os_read_write_bytes"]["median_delta_pct"],
            100.0,
        )


if __name__ == "__main__":
    unittest.main()
