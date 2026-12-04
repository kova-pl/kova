#!/usr/bin/env python3
"""Regression tests for KOV-367 (N-11): AArch64 ELF64 + Mach-O arm64 direct writer and lite SDK split."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n11_aarch64_and_lite_sdk.run_n11_experiment import (
    OBJDUMP_BIN,
    READOBJ_BIN,
    verify_aarch64_blind_tools,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "n11_aarch64_and_lite_sdk"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "N-11"


class TestKov367N11Aarch64LiteSdk(unittest.TestCase):
    def test_committed_aarch64_report_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "aarch64_and_packaging_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["elf_aarch64_verified"])
        self.assertTrue(rep["macho_arm64_verified"])
        self.assertGreater(rep["packaging_footprint_audit"]["host_libllvm22_shared_mib"], 100.0)

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)

    @unittest.skipUnless(Path(OBJDUMP_BIN).exists() and Path(READOBJ_BIN).exists(), "LLVM binutils required")
    def test_live_aarch64_elf_and_macho_blind_verification(self) -> None:
        work = Path.home() / ".cache" / "keel_n11_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            rep = verify_aarch64_blind_tools(work)
            self.assertTrue(rep["elf_aarch64_verified"])
            self.assertTrue(rep["macho_arm64_verified"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
