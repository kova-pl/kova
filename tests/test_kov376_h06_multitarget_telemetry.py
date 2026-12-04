#!/usr/bin/env python3
"""Regression tests for KOV-376 (H-06): 6-target LLVMJITLink relocation matrix and 5-point telemetry."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.h06_multitarget_jitlink_telemetry.run_h06_experiment import (
    CLANGXX_BIN,
    CLANG_BIN,
    build_probe_binary,
    run_six_target_matrix,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "h06_multitarget_jitlink_telemetry"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "H-06"


class TestKov376H06MultitargetTelemetry(unittest.TestCase):
    def test_committed_matrix_and_telemetry_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "multitarget_and_telemetry_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["all_six_targets_verified"])
        self.assertEqual(rep["supported_jitlink_targets"], 5)
        self.assertEqual(rep["explicit_fallback_targets"], 1)
        self.assertEqual(rep["coff_x64_invariant_proof"]["small_model_near_1gib_with_imagebase_status"], "jitlink_ok")
        self.assertEqual(rep["coff_x64_invariant_proof"]["large_model_far_42tib_status"], "jitlink_ok")

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)

    @unittest.skipUnless(Path(CLANG_BIN).exists() and Path(CLANGXX_BIN).exists(), "LLVM 22 required")
    def test_live_six_target_jitlink_probe(self) -> None:
        work = Path.home() / ".cache" / "keel_h06_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            probe = build_probe_binary(work)
            mat = run_six_target_matrix(work, probe)
            self.assertTrue(mat["all_six_targets_verified"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
