#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-359 (N-02) TargetLayout & AbiClassifier study."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n02_target_layout_abi.target_layout_and_abi import (
    FieldSpec,
    StructSpec,
    classify_return_abi,
    compute_type_layout,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
N02_DIR = REPO_ROOT / "research" / "n02_target_layout_abi"
N02_RUNS = REPO_ROOT / "research" / "runs" / "N-02"


class TestKov359N02TargetLayoutAbi(unittest.TestCase):
    def test_cross_target_abi_edge_cases_hfa_and_win64_non_pow2(self) -> None:
        # 24-byte 3x f64 HFA: hidden_sret on SysV64 (>16B) and Win64 (>8B), but direct_hfa on AArch64!
        hfa_3d = StructSpec("Hfa3d", (FieldSpec("x", "f64"), FieldSpec("y", "f64"), FieldSpec("z", "f64")))
        self.assertEqual(compute_type_layout(hfa_3d, "x86_64-unknown-linux-gnu").size, 24)
        self.assertTrue(classify_return_abi(hfa_3d, "x86_64-unknown-linux-gnu").sret_used)
        self.assertFalse(classify_return_abi(hfa_3d, "aarch64-unknown-linux-gnu").sret_used)
        self.assertEqual(classify_return_abi(hfa_3d, "aarch64-apple-darwin").mode, "direct_hfa")

        # 6-byte struct (3x u16): direct in SysV64/AAPCS64, but hidden_sret on Win64 (6 not in {1,2,4,8})!
        agg_6b = StructSpec("Agg6B", (FieldSpec("a", "u16"), FieldSpec("b", "u16"), FieldSpec("c", "u16")))
        self.assertEqual(compute_type_layout(agg_6b, "x86_64-pc-windows-msvc").size, 6)
        self.assertFalse(classify_return_abi(agg_6b, "x86_64-unknown-linux-gnu").sret_used)
        self.assertTrue(classify_return_abi(agg_6b, "x86_64-pc-windows-msvc").sret_used)

    def test_oracle_zero_divergence_and_r1_r2_replays(self) -> None:
        oracle = json.loads((N02_DIR / "differential_oracle_report.json").read_text(encoding="utf-8"))
        self.assertEqual(oracle["total_type_target_pairs_verified"], 1200)
        self.assertEqual(oracle["total_divergences"], 0)

        for run_name, exp_state in (
            ("pilot-20261204-r1", "pilot_completed"),
            ("confirm-20261204-r1", "inconclusive"),
            ("pilot-20261204-r2", "pilot_completed"),
            ("confirm-20261204-r2", "adopted"),
        ):
            rdir = N02_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(record["state"], exp_state)
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)

        r2_sum = json.loads((N02_RUNS / "confirm-20261204-r2" / "analysis_summary.json").read_text(encoding="utf-8"))
        delta = r2_sum["paired_session_block_comparisons"]["N02-300structs-4targets-abi-batch"][
            "B_pure_stage1_layout_abi_vs_A_llvm_datalayout_bridge"
        ]["wall_ms"]["median_delta_pct"]
        self.assertLessEqual(delta, -80.0)


if __name__ == "__main__":
    unittest.main()
