#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-364 (N-08) DWARF & .eh_frame debug emitter study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.n08_dwarf_ehframe.run_n08_experiment import run_dwarf_and_unwind_oracle


REPO_ROOT = Path(__file__).resolve().parents[1]
N08_RUNS = REPO_ROOT / "research" / "runs" / "N-08"


class TestKov364N08DwarfEhframe(unittest.TestCase):
    def test_live_dwarfdump_verify_unwind_and_llvm_symbolizer(self) -> None:
        cache_base = Path.home() / ".cache"
        cache_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache_base) as td:
            rep = run_dwarf_and_unwind_oracle(Path(td))
            self.assertTrue(rep["all_g3_debug_unwind_gates_passed"])
            self.assertEqual(rep["dwarfdump_verify_obj"], "No errors.")
            self.assertEqual(rep["dwarfdump_verify_exe"], "No errors.")
            self.assertIn("math_trap.kova:27", rep["symbolized_kovar_callsite"])

    def test_pilot_and_confirm_replay_and_debug_speedup(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = N08_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["N08-48fns-edit4-dwarf-debug-link"][
                "A_llvm_ir_clang_g_o0"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((N08_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        cmps = confirm["paired_session_block_comparisons"]["N08-48fns-edit4-dwarf-debug-link"]
        self.assertLessEqual(
            cmps["B_native_elf64_dwarf_ehframe_vs_A_llvm_ir_clang_g_o0"]["wall_ms"]["median_delta_pct"],
            -40.0,
        )


if __name__ == "__main__":
    unittest.main()
