#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-351 (F-03) input discovery experiment."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.f03_input_discovery.fault_suite import ALL_EIGHT_FAULTS, run_full_fault_suite
from research.f03_input_discovery.snapshot_engine import (
    InputDiscoveryWorkspaceState,
    SIMULATED_NETWORK_FS_PROFILE,
    run_discovery_candidate,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
F03_RUNS = REPO_ROOT / "research" / "runs" / "F-03"


class TestKov351F03InputDiscovery(unittest.TestCase):
    def test_stage_a_eight_fault_suite_vetoes_naive_stat_and_passes_guarded_candidates(self) -> None:
        report = run_full_fault_suite()
        self.assertEqual(report["total_fault_runs"], len(ALL_EIGHT_FAULTS) * 5 * 2)
        self.assertEqual(
            report["passing_candidates"],
            [
                "A_full_content_hash",
                "B_controlled_snapshot_event_gen",
                "C_git_object_bridge_verified",
                "D_batch_dir_scan_guarded_index",
            ],
        )
        self.assertIn("X_unverified_stat_mtime_only", report["vetoed_candidates"])
        self.assertTrue(report["external_symlink_escape_blocked"])

    def test_network_filesystem_forces_automatic_fallback_to_full_hash(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kovar_f03_netfs_") as tmp:
            root = Path(tmp) / "ws"
            (root / "src").mkdir(parents=True)
            (root / "src" / "lib.kova").write_text("package p\npub fn x() -> i64 { return 1 }\n", encoding="utf-8")
            st = InputDiscoveryWorkspaceState(Path(tmp) / "state")
            res = run_discovery_candidate(
                "D_batch_dir_scan_guarded_index",
                worktree_root=root,
                search_dirs=["src"],
                state=st,
                fs_profile=SIMULATED_NETWORK_FS_PROFILE,
            )
            self.assertTrue(res.metrics.fallback_to_full_hash)
            self.assertEqual(res.metrics.cache_index_hits, 0)

    def test_pilot_and_confirm_artifacts_validate_and_replay_byte_for_byte(self) -> None:
        for run_name, expected_phase, expected_tail_status in (
            ("pilot-20261204-r1", "pilot", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "confirm", "stable_confirm_eligible"),
        ):
            run_dir = F03_RUNS / run_name
            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
            saved_summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))

            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(record["dataset_phase"], expected_phase)

            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved_summary)

            d_dist = replayed["per_workload_distributions"]["C5-f03-multipkg-96files"][
                "D_batch_dir_scan_guarded_index"
            ]["os_read_bytes"]
            self.assertEqual(d_dist["p95_estimate_status"], expected_tail_status)

    def test_confirm_demonstrates_d_wins_on_both_bytes_read_and_wall_time_with_setup_included(self) -> None:
        summary = json.loads((F03_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        c5_comp = summary["paired_session_block_comparisons"]["C5-f03-multipkg-96files"]
        d_vs_a = c5_comp["D_batch_dir_scan_guarded_index_vs_A_full_content_hash"]
        b_vs_a = c5_comp["B_controlled_snapshot_event_gen_vs_A_full_content_hash"]

        self.assertLessEqual(d_vs_a["os_read_bytes"]["median_delta_pct"], -50.0)
        self.assertLess(d_vs_a["wall_ms"]["median_delta_pct"], 0.0)
        # Physical read-only file snapshot setup cost makes B slower than D over 2-event sessions.
        self.assertGreater(b_vs_a["wall_ms"]["median_delta_pct"], d_vs_a["wall_ms"]["median_delta_pct"])


if __name__ == "__main__":
    unittest.main()
