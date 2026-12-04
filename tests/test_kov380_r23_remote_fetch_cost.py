#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-380 (R-23) remote fetch & net-cost boundary study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r23_remote_fetch_cost.remote_transport_fixture import (
    LinkProfile,
    RemoteCacheFixtureServer,
    fetch_or_recompute,
    select_cost_aware_strategy,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
R23_DIR = REPO_ROOT / "research" / "r23_remote_fetch_cost"
R23_RUNS = REPO_ROOT / "research" / "runs" / "R-23"


class TestKov380R23RemoteFetchCost(unittest.TestCase):
    def test_live_offset_space_resume_and_bitflip_degradation(self) -> None:
        payload = (b"KOVAR_ELF64_SECTION_PAYLOAD_" * 1200) + b"TAIL"
        server = RemoteCacheFixtureServer()
        try:
            cref = server.put_blob("ns_unit", payload)
            with tempfile.TemporaryDirectory() as td:
                tpath = Path(td)
                # 1. Compressed midstream truncation resumes cleanly via HTTP 206 in representation_wire space.
                server.set_fault_mode("truncate_once")
                r_ok = fetch_or_recompute(
                    server.base_url,
                    cref,
                    encoding="zlib",
                    cas_dir=tpath / "cas1",
                    local_recompute_fn=lambda: payload,
                )
                self.assertEqual(r_ok["source"], "remote_cache")
                self.assertTrue(r_ok["resumed_206"])

                # 2. Mixing identity_uncompressed offset space with zlib is rejected and falls back cleanly.
                server.set_fault_mode(None)
                r_mix = fetch_or_recompute(
                    server.base_url,
                    cref,
                    encoding="zlib",
                    override_offset_space="identity_uncompressed",
                    cas_dir=tpath / "cas2",
                    local_recompute_fn=lambda: payload,
                )
                self.assertEqual(r_mix["source"], "local_recompute_fallback")

                # 3. Bitflip corrupt wire stream never pollutes CAS and degrades to local recompute.
                server.set_fault_mode("bitflip_once")
                r_flip = fetch_or_recompute(
                    server.base_url,
                    cref,
                    encoding="identity",
                    cas_dir=tpath / "cas3",
                    local_recompute_fn=lambda: payload,
                )
                self.assertEqual(r_flip["source"], "local_recompute_fallback")
                self.assertEqual((tpath / "cas3" / cref.uncompressed_sha256).read_bytes(), payload)

                # 4. Selector skips WAN for small artifacts and picks remote_zlib for large CI bundles.
                small_ref = server.put_blob("ns_unit", b"x" * 2048)
                self.assertEqual(
                    select_cost_aware_strategy(
                        small_ref, LinkProfile("wan", rtt_ms=80.0, bandwidth_mbps=25.0), est_local_compile_ms=18.0
                    ),
                    "local_recompute",
                )
                self.assertEqual(
                    select_cost_aware_strategy(
                        cref, LinkProfile("ci", rtt_ms=12.0, bandwidth_mbps=200.0), est_local_compile_ms=400.0
                    ),
                    "remote_zlib",
                )
        finally:
            server.close()

    def test_pilot_and_confirm_replay_and_crossover_thresholds(self) -> None:
        fault_rep = json.loads((R23_DIR / "fault_and_resume_report.json").read_text(encoding="utf-8"))
        self.assertTrue(fault_rep["all_fault_gates_passed"])
        self.assertEqual(fault_rep["corrupt_cas_blobs_published"], 0)

        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = R23_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["R23-large-bundle-ci-200mbps-12ms"][
                "A_local_recompute_only"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((R23_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        large_cmp = confirm["paired_session_block_comparisons"]["R23-large-bundle-ci-200mbps-12ms"]
        small_cmp = confirm["paired_session_block_comparisons"]["R23-small-cgu-wan-25mbps-80ms"]
        self.assertLessEqual(
            large_cmp["D_cost_aware_hybrid_selector_vs_A_local_recompute_only"]["wall_ms"]["median_delta_pct"],
            -40.0,
        )
        self.assertLessEqual(
            small_cmp["D_cost_aware_hybrid_selector_vs_A_local_recompute_only"]["wall_ms"]["median_delta_pct"],
            10.0,
        )
        self.assertGreater(
            small_cmp["B_always_remote_identity_vs_A_local_recompute_only"]["wall_ms"]["median_delta_pct"],
            100.0,
        )


if __name__ == "__main__":
    unittest.main()
