#!/usr/bin/env python3
"""Regression tests for KOV-366 (N-10): Streaming ScratchArena IR lifecycle, bounded queue & grant conservation."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n10_streaming_arena_ir_lifecycle.run_n10_experiment import (
    CLANG_BIN,
    _build_c_arena_pipeline,
    verify_streaming_arena_and_grant_oracle,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "n10_streaming_arena_ir_lifecycle"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "N-10"


class TestKov366N10StreamingArena(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "streaming_arena_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertGreaterEqual(rep["live_memory_reduction_pct"], 99.0)
        self.assertLessEqual(rep["per_fn_scratch_high_water_bytes"], 131072)
        self.assertTrue(rep["grant_cancellation_ticket_leak_zero"])

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            s = json.loads((rd / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)
            if ph == "confirm":
                comps = s["paired_session_block_comparisons"]
                self.assertLessEqual(
                    comps["N10-flood-2000fn-plus-giant-fn"]["B_streaming_scratch_arena_bounded_queue_vs_A_whole_pkg_retained_ir"]["simultaneous_tree_peak_rss_kib"]["median_delta_pct"],
                    -80.0,
                )

    @unittest.skipUnless(Path(CLANG_BIN).exists(), "Clang 22 required")
    def test_live_streaming_arena_oracle(self) -> None:
        work = Path.home() / ".cache" / "keel_n10_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            pipe_bin = _build_c_arena_pipeline(work)
            rep = verify_streaming_arena_and_grant_oracle(work, pipe_bin)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
