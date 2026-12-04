#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-362 (N-06) ELF64 direct writer & container study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n06_elf64_container.run_n06_experiment import run_bidirectional_cross_link_check


REPO_ROOT = Path(__file__).resolve().parents[1]
N06_DIR = REPO_ROOT / "research" / "n06_elf64_container"
N06_RUNS = REPO_ROOT / "research" / "runs" / "N-06"


class TestKov362N06Elf64Container(unittest.TestCase):
    def test_live_bidirectional_c_clang_cross_link_execution(self) -> None:
        (Path.home() / '.cache').mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=Path.home() / '.cache') as td:
            rep = run_bidirectional_cross_link_check(Path(td))
            self.assertTrue(rep["all_g2_cross_link_gates_passed"])
            self.assertEqual(rep["execution_output"]["plt32_call_result"], 78)
            self.assertTrue(rep["execution_output"]["sret_24b_verified"])
            self.assertTrue(rep["execution_output"]["checked_overflow_verified"])

    def test_pilot_and_confirm_replay_and_container_thresholds(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = N06_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["N06-64fns-edit4-compile-and-link"][
                "A_llvm_ir_clang_o0_baseline"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((N06_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        cmps = confirm["paired_session_block_comparisons"]["N06-64fns-edit4-compile-and-link"]
        self.assertLessEqual(
            cmps["B_direct_elf64_obj_plus_sidecar_vs_A_llvm_ir_clang_o0_baseline"]["wall_ms"]["median_delta_pct"],
            -40.0,
        )
        self.assertGreater(
            cmps["C_custom_envelope_unpack_at_link_vs_A_llvm_ir_clang_o0_baseline"]["os_write_bytes"]["median_delta_pct"],
            500.0,
        )


if __name__ == "__main__":
    unittest.main()
