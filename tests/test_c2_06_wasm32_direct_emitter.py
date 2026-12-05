#!/usr/bin/env python3
"""Unit tests for C2-06 (KOV-738) Direct Streaming Wasm32 Emitter & Chunk Hot-Swap."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_06_wasm32_direct_emitter.run_c2_06_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_06_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC206Wasm32DirectEmitter(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "wasm32_direct_emitter_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["validHost"])
        self.assertTrue(oracle["validPatch"])
        self.assertTrue(oracle["memoryPreserved"])
        self.assertEqual(oracle["postPatchGot7"], oracle["postPatchExp7"])
        self.assertEqual(oracle["slot7Invocations"], 2)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_v8_wasm_validate_and_table_hotswap(self) -> None:
        work = Path.home() / ".cache" / "test_c2_06_wasm"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_06_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["memoryPreserved"])
            self.assertLess(res["patchWasmBytes"], 300)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
