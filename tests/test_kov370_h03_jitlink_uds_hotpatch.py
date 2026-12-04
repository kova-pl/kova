#!/usr/bin/env python3
"""Regression tests for KOV-370 / GitHub #141 (H-03): Out-of-process LLVMJITLink + C11 keel_hotpatch_rt."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from research.h03_jitlink_uds_hotpatch.direct_elf64_patch_gen import (
    emit_native_leaf_patch_elf64,
)
from research.h03_jitlink_uds_hotpatch.run_h03_experiment import (
    CLANGXX_BIN,
    CLANG_BIN,
    build_h03_binaries,
    run_stage_a_oracle_suite,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "h03_jitlink_uds_hotpatch"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "H-03"


class TestKov370H03JitlinkUdsHotpatch(unittest.TestCase):
    def test_microkernel_line_budget_and_zero_llvm_includes(self) -> None:
        rt_c = (MOD_DIR / "keel_hotpatch_rt.c").read_text(encoding="utf-8")
        rt_h = (MOD_DIR / "keel_hotpatch_rt.h").read_text(encoding="utf-8")
        self.assertLessEqual(len(rt_c.splitlines()), 300)
        self.assertNotIn("llvm/", rt_c)
        self.assertNotIn("llvm/", rt_h)
        self.assertNotIn("orc", rt_c.lower())

    def test_direct_elf64_patch_generator_header_and_sections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            obj = Path(td) / "leaf.o"
            nbytes = emit_native_leaf_patch_elf64(obj, "test_leaf_sym", scale_imm=7, badge_imm=42)
            self.assertGreater(nbytes, 200)
            raw = obj.read_bytes()
            self.assertEqual(raw[:4], b"\x7fELF")
            self.assertIn(b".note.GNU-stack\x00", raw)
            self.assertIn(b".eh_frame\x00", raw)

    def test_committed_oracle_report_and_runs_pass_schema_and_thresholds(self) -> None:
        oracle = json.loads((MOD_DIR / "jitlink_uds_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["all_proofs_passed"])
        for key in (
            "P1_zero_llvm_in_target_proc",
            "P2_hybrid_native_and_llvm_objects",
            "P3_far_address_got_jump_stub",
            "P4_live_ehframe_unwind_and_scc_retire",
            "P5_strict_wx_audit",
            "P6_daemon_crash_isolation",
        ):
            self.assertTrue(oracle["proofs"][key]["passed"], key)

        for sub, exp_phase, exp_state in (
            ("pilot-20261204-r1", "pilot", "pilot_completed"),
            ("confirm-20261204-r1", "confirm", "adopted"),
        ):
            rdir = RUNS_DIR / sub
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            summary = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(manifest["phase"], exp_phase)
            self.assertEqual(record["state"], exp_state)
            if exp_phase == "confirm":
                for wl in ("H03-native-elf64-leaf-patch", "H03-llvm-hybrid-got-ehframe-patch"):
                    delta = summary["paired_session_block_comparisons"][wl][
                        "B_jitlink_uds_microkernel_vs_A_clang_shared_dlopen"
                    ]["wall_ms"]["median_delta_pct"]
                    self.assertLessEqual(delta, -90.0)

    @unittest.skipUnless(
        Path(CLANG_BIN).exists() and Path(CLANGXX_BIN).exists(),
        "LLVM 22 toolchain not installed on runner",
    )
    def test_live_two_process_uds_oracle_suite(self) -> None:
        work_dir = Path.home() / ".cache" / "keel_h03_unittest_exec"
        if work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            meta = build_h03_binaries(work_dir)
            self.assertFalse(meta["ui_ldd_has_llvm"])
            report = run_stage_a_oracle_suite(work_dir, meta)
            self.assertTrue(report["all_proofs_passed"])
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
