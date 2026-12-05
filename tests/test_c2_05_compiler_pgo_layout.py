#!/usr/bin/env python3
"""Unit tests for C2-05 (KOV-737) Two-Stage LLVM PGO & ExtTSP Hot/Cold Block Layout."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_05_compiler_pgo_layout.run_c2_05_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_05_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC205CompilerPgoLayout(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "compiler_pgo_layout_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["train_holdout_disjoint"])
        self.assertTrue(oracle["disjoint_guard_ok"])
        self.assertEqual(oracle["holdout_stage1_file_count"], 47)
        self.assertGreater(oracle["profdata_bytes"], 100)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_llvm_pgo_pipeline_and_disjoint_guard(self) -> None:
        work = Path.home() / ".cache" / "test_c2_05_pgo"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_05_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["disjoint_guard_ok"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
