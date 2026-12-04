#!/usr/bin/env python3
"""Regression tests for KOV-363 (N-07): In-place pwrite() ELF64 binary patcher + Split DWARF (.dwo) verification."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n07_inplace_elf_patch_split_dwarf.run_n07_experiment import (
    CLANG_BIN,
    DWARFDUMP_BIN,
    _build_c_inplace_patcher,
    verify_inplace_elf_and_split_dwarf_oracle,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "n07_inplace_elf_patch_split_dwarf"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "N-07"


class TestKov363N07InplaceElfPatch(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "inplace_elf_split_dwarf_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["rc_initial_elf"], 42)
        self.assertEqual(rep["rc_after_inslot_pwrite"], 77)
        self.assertEqual(rep["rc_after_slop_jmp_rel32_grow"], 113)
        self.assertTrue(rep["prepare_failure_preserves_running_binary_sha256"])
        self.assertTrue(rep["split_dwarf_skeleton_and_dwo_verified"])

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            s = json.loads((rd / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)
            if ph == "confirm":
                comps = s["paired_session_block_comparisons"]
                self.assertLessEqual(
                    comps["N07-cli-inc-512fn-inslot-edit"]["C_inplace_elf_pwrite_split_dwarf_vs_A_full_link_inline_dwarf_bfd"]["wall_ms"]["median_delta_pct"],
                    -95.0,
                )
                self.assertLessEqual(
                    comps["N07-cli-inc-512fn-grown-fn-slop"]["C_inplace_elf_pwrite_split_dwarf_vs_A_full_link_inline_dwarf_bfd"]["wall_ms"]["median_delta_pct"],
                    -95.0,
                )

    @unittest.skipUnless(Path(CLANG_BIN).exists() and Path(DWARFDUMP_BIN).exists(), "Clang 22 & llvm-dwarfdump required")
    def test_live_elf64_pwrite_and_split_dwarf_oracle(self) -> None:
        work = Path.home() / ".cache" / "keel_n07_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            patcher_bin = _build_c_inplace_patcher(work)
            rep = verify_inplace_elf_and_split_dwarf_oracle(work, patcher_bin)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
