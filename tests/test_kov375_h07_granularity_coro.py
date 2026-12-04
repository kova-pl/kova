#!/usr/bin/env python3
"""Regression tests for KOV-375 (H-07): Sub-function granularity rejection and coroutine coexistence."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.h07_granularity_coro_coexistence.run_h07_experiment import (
    CLANGXX_BIN,
    CLANG_BIN,
    build_h07_binaries,
    run_coro_coexistence_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "h07_granularity_coro_coexistence"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "H-07"


class TestKov375H07GranularityCoro(unittest.TestCase):
    def test_committed_coro_oracle_and_rejected_subblock_runs(self) -> None:
        coro = json.loads((MOD_DIR / "coro_coexistence_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(coro["passed"])
        self.assertTrue(coro["epoch1_slab_reclaimed_immediately_on_coro_destroy"])

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "rejected")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            s = json.loads((rd / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)
            if ph == "confirm":
                delta = s["paired_session_block_comparisons"]["H07-patch-plus-1p5M-hotloop-turnaround"][
                    "B_subfunction_escaped_env_block_vs_A_function_code_unit"
                ]["wall_ms"]["median_delta_pct"]
                self.assertGreater(delta, 0.0)

    @unittest.skipUnless(Path(CLANG_BIN).exists() and Path(CLANGXX_BIN).exists(), "LLVM 22 required")
    def test_live_coroutine_cross_epoch_coexistence(self) -> None:
        work = Path.home() / ".cache" / "keel_h07_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            bins = build_h07_binaries(work)
            rep = run_coro_coexistence_oracle(work, bins)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
