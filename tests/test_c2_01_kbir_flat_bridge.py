#!/usr/bin/env python3
"""Unit tests for C2-01 (KOV-733) Binary Flat KBIR Zero-Copy Bridge & Sema Snapshot."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_01_kbir_flat_bridge.run_c2_01_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_01_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC201KbirFlatBridge(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "kbir_flat_bridge_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["corruption_gates_passed"])
        self.assertGreater(oracle["wire_reduction_pct"], 30.0)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_cpp23_header_and_seed_kir_oracle(self) -> None:
        work = Path.home() / ".cache" / "test_c2_01_kbir"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_01_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["corruption_gates_passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
