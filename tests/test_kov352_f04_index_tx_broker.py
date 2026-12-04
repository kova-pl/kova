#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-352 (F-04) cache index tx and broker experiment."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.f04_index_tx_broker.broker_and_faults import (
    ShortLivedUnixBroker,
    _broker_rpc,
    run_kill_point_and_gc_fault_suite,
)
from research.f04_index_tx_broker.index_adapters import create_index_adapter
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
F04_RUNS = REPO_ROOT / "research" / "runs" / "F-04"


class TestKov352F04IndexTxBroker(unittest.TestCase):
    def test_stage_a_kill_points_gc_race_and_negative_control_veto(self) -> None:
        report = run_kill_point_and_gc_fault_suite()
        for aid in (
            "A_loose_index_recoverable",
            "B_sealed_segment_tx_log",
            "C_local_sqlite_wal",
        ):
            self.assertTrue(report["per_adapter"][aid]["all_passed"], f"{aid} failed: {report['per_adapter'][aid]}")
        self.assertTrue(report["negative_control_x_vetoed_on_dangling_gc_publish"])
        self.assertTrue(report["sqlite_wal_network_fs_refused"])

    def test_short_lived_unix_broker_survives_restart_and_preserves_committed_entries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kovar_f04_broker_") as tmp:
            store_dir = Path(tmp) / "store"
            sock_path = Path(tmp) / "b.sock"
            adp = create_index_adapter("A_loose_index_recoverable", store_dir, fsync_commits=False)
            blob = adp.write_cas_blob(b"broker-test-blob")
            broker = ShortLivedUnixBroker(adp, sock_path)
            broker.start()
            try:
                lr = _broker_rpc(
                    sock_path,
                    {"op": "acquire_lease", "action_key": "k_persist", "producer_id": "cli0", "now_ms": 100},
                )
                self.assertTrue(lr["ok"])
                pr = _broker_rpc(
                    sock_path,
                    {
                        "op": "publish",
                        "lease": lr["lease"],
                        "manifest_digest": "m_persist",
                        "blob_digests": [blob],
                        "now_ms": 110,
                    },
                )
                self.assertTrue(pr["ok"])
                broker.restart()
                hit = _broker_rpc(sock_path, {"op": "lookup", "action_key": "k_persist"})
                self.assertTrue(hit["ok"])
                self.assertEqual(hit["entry"]["manifest_digest"], "m_persist")
            finally:
                broker.stop()

    def test_pilot_and_confirm_artifacts_validate_and_replay_byte_for_byte(self) -> None:
        for run_name, expected_phase, expected_tail in (
            ("pilot-20261204-r1", "pilot", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "confirm", "stable_confirm_eligible"),
        ):
            run_dir = F04_RUNS / run_name
            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
            saved_summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))

            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(record["dataset_phase"], expected_phase)

            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved_summary)

            a_dist = replayed["per_workload_distributions"]["W1-c4-multi-worktree"]["A_loose_inproc"]["wall_ms"]
            self.assertEqual(a_dist["p95_estimate_status"], expected_tail)

    def test_confirm_shows_pure_kovar_loose_inproc_outperforms_sqlite_and_ipc_broker_on_latency(self) -> None:
        summary = json.loads((F04_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        for wl in ("W1-c4-multi-worktree", "W2-c16-high-contention"):
            comp = summary["paired_session_block_comparisons"][wl]
            self.assertGreater(comp["C_sqlite_wal_inproc_vs_A_loose_inproc"]["wall_ms"]["median_delta_pct"], 0.0)
            self.assertGreater(comp["A_loose_broker_vs_A_loose_inproc"]["wall_ms"]["median_delta_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
