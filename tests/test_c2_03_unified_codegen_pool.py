#!/usr/bin/env python3
"""Unit tests for C2-03 (KOV-735) Unified Cross-Package & Intra-Package CGU Token Pool."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_03_unified_codegen_pool.run_c2_03_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_03_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC203UnifiedCodegenPool(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "unified_codegen_pool_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertLessEqual(oracle["c_peak_contexts"], 4)
        self.assertEqual(oracle["c_context_inits"], 4)
        self.assertTrue(oracle["cancel_and_exception_safe"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_cpp23_pool_and_cancel_safety(self) -> None:
        work = Path.home() / ".cache" / "test_c2_03_pool"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_03_oracle(work)
            self.assertTrue(res["passed"])
            self.assertLessEqual(res["c_peak_contexts"], 4)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
