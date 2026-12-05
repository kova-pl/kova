#!/usr/bin/env python3
"""Unit tests for C2-02 (KOV-734) Signature-Level `may_suspend` & `ContextSlot` CGU Unlock."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_02_coro_ctx_cgu_unlock.run_c2_02_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_02_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC202CoroCtxCguUnlock(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "coro_ctx_cgu_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["scc_mutual_recursion_colored"])
        self.assertEqual(oracle["body_edit_cgu_hits"], 15)
        self.assertEqual(oracle["suspend_flip_invalidated_shards"], 3)
        self.assertTrue(oracle["ctx_mismatch_rejected"])
        self.assertTrue(oracle["binary_output_exact"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_scc_and_clang_cgu_oracle(self) -> None:
        work = Path.home() / ".cache" / "test_c2_02_coro_cgu"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_02_oracle(work)
            self.assertTrue(res["passed"])
            self.assertEqual(res["body_edit_cgu_hits"], 15)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
