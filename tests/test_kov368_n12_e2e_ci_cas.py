#!/usr/bin/env python3
"""Regression tests for KOV-368 (N-12): End-to-end 512-fn Cold Debug & CI Shared-CAS turnaround."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n12_e2e_hybrid_ci_cas.run_n12_experiment import (
    CLANG_BIN,
    _build_c_native_emitter,
    verify_cross_runner_cas_oracle,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "n12_e2e_hybrid_ci_cas"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "N-12"


class TestKov368N12E2eCiCas(unittest.TestCase):
    def test_committed_ci_cas_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "ci_shared_cas_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertTrue(rep["zero_runner_path_leaks"])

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
                    comps["N12-ci-pr-debug-5pct-delta-cas"]["B_kovar_v051_hybrid_and_shared_cas_vs_A_llvm_cgu_no_cross_worktree_cas"]["wall_ms"]["median_delta_pct"],
                    -90.0,
                )
                self.assertLessEqual(
                    comps["N12-ci-release-o3-5pct-delta-cas"]["B_kovar_v051_hybrid_and_shared_cas_vs_A_llvm_cgu_no_cross_worktree_cas"]["wall_ms"]["median_delta_pct"],
                    -80.0,
                )

    @unittest.skipUnless(Path(CLANG_BIN).exists(), "Clang 22 required")
    def test_live_cross_runner_cas_path_independence(self) -> None:
        work = Path.home() / ".cache" / "keel_n12_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            em = _build_c_native_emitter(work)
            rep = verify_cross_runner_cas_oracle(work, em)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
