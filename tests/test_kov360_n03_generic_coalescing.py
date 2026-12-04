#!/usr/bin/env python3
"""Regression tests for KOV-360 (N-03): Function & generic instance granularity, stable identity & ABI-shape GEC."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n03_fn_generic_identity_coalescing.run_n03_experiment import (
    CLANG_BIN,
    verify_identity_and_coalescing_oracle,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "n03_fn_generic_identity_coalescing"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "N-03"


class TestKov360N03GenericCoalescing(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "identity_coalescing_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertTrue(rep["line_shift_stable"])
        self.assertTrue(rep["closure_disambiguation_ok"])
        self.assertTrue(rep["scc_invalidation_ok"])
        self.assertTrue(rep["reflection_type_name_isolated"])
        self.assertTrue(rep["safe_thunk_pointer_inequality_verified"])
        self.assertGreaterEqual(rep["generic_codegen_reduction_pct"], 50.0)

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
                    comps["N03-private-fn-edit-16pkg"]["B_logical_fn_pack_abi_gec_cas_vs_A_pkg_cgu_full_monomorph"]["wall_ms"]["median_delta_pct"],
                    -20.0,
                )
                self.assertLessEqual(
                    comps["N03-cross-pkg-generic-cas-24inst"]["B_logical_fn_pack_abi_gec_cas_vs_A_pkg_cgu_full_monomorph"]["wall_ms"]["median_delta_pct"],
                    -20.0,
                )

    @unittest.skipUnless(Path(CLANG_BIN).exists(), "Clang 22 required")
    def test_live_identity_and_safe_thunk_oracle(self) -> None:
        work = Path.home() / ".cache" / "keel_n03_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            rep = verify_identity_and_coalescing_oracle(work)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
