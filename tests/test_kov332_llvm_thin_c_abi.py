#!/usr/bin/env python3
"""Unit and replay tests for KOV-332 (E0-LLVM-THIN-ABI) zero-C++ llvm-c boundary."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n13_llvm_thin_c_abi.run_kov332_experiment import build_responsibility_ledger_and_verify

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-LLVM-THIN-ABI"


class TestKov332LlvmThinCAbi(unittest.TestCase):
    def test_libllvm22_pure_c_abi_and_error_disposal(self) -> None:
        rep = build_responsibility_ledger_and_verify()
        self.assertTrue(rep["all_kov332_gates_passed"])
        self.assertTrue(rep["elf_magic_verified"])
        self.assertTrue(rep["invalid_pass_error_disposed_cleanly"])

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)


if __name__ == "__main__":
    unittest.main()
