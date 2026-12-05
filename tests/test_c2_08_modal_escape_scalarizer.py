#!/usr/bin/env python3
"""Unit tests for C2-08 (KOV-740) HIR Modal Escape Analysis & Local Arena Scalarization."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_08_modal_escape_scalarizer.run_c2_08_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_08_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC208ModalEscapeScalarizer(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "modal_escape_scalarizer_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertEqual(oracle["total_scalarized_allocs"], 320)
        self.assertEqual(oracle["total_kept_heap_allocs"], 16)
        self.assertEqual(oracle["suspend_crossing_caught"], 6)
        self.assertEqual(oracle["return_escape_caught"], 5)
        self.assertEqual(oracle["outer_escape_caught"], 5)
        self.assertEqual(oracle["digest_A"], oracle["digest_C"])
        self.assertLess(oracle["obj_bytes_C"], oracle["obj_bytes_A"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_hir_escape_and_suspend_safety_oracle(self) -> None:
        work = Path.home() / ".cache" / "test_c2_08_modal"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_08_oracle(work)
            self.assertTrue(res["passed"])
            self.assertEqual(res["digest_A"], res["digest_C"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
