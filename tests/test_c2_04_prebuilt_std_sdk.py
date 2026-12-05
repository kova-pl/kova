#!/usr/bin/env python3
"""Unit tests for C2-04 (KOV-736) Precompiled Frozen `std.kbm3` & Prelinked SDK."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_04_prebuilt_std_sdk.run_c2_04_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_04_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC204PrebuiltStdSdk(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "prebuilt_std_sdk_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertGreaterEqual(oracle["std_keel_files"], 35)
        self.assertGreater(oracle["indexed_pub_symbols"], 200)
        self.assertTrue(oracle["abi_epoch_guard"])
        self.assertTrue(oracle["target_triple_guard"])
        self.assertTrue(oracle["binary_output_exact"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_std_kbm3_mmap_and_guards(self) -> None:
        work = Path.home() / ".cache" / "test_c2_04_std_sdk"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_04_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["abi_epoch_guard"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
