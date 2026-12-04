#!/usr/bin/env python3
"""Unit tests for E0-JIT-COMPTIME W^X x86_64 comptime JIT and table-driven derive."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.e0_wx_jit_comptime_table_derive.run_e0_jit_comptime_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    _build_jit_driver,
    verify_jit_comptime_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestE0WxJitComptimeTableDerive(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "wx_jit_comptime_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertEqual(oracle["fuel_trap_rc"], -101)
        self.assertEqual(oracle["bounds_trap_rc"], -102)
        self.assertGreater(oracle["derive_artifact_reduction_pct"], 85.0)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_wx_jit_traps_and_equivalence(self) -> None:
        work = Path.home() / ".cache" / "test_e0_jit_comptime"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            bin_file = _build_jit_driver(work)
            res = verify_jit_comptime_oracle(bin_file)
            self.assertTrue(res["passed"])
            self.assertTrue(res["remaining_fuel_exact_match"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
