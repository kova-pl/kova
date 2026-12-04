#!/usr/bin/env python3
"""Regression tests for KOV-349 (F-01): Semantic query granularity & UsedSymbols symbol-level cutoff."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.f01_sema_granularity_symbol_cutoff.run_f01_experiment import verify_symbol_cutoff_and_cycle_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "f01_sema_granularity_symbol_cutoff"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "F-01"


class TestKov349F01SymbolCutoff(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "symbol_cutoff_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertEqual(rep["unrelated_pub_addition_false_rechecks"], 0)
        self.assertTrue(rep["negative_shadow_detected"])
        self.assertTrue(rep["signature_change_detected"])
        self.assertTrue(rep["cycle_and_cancellation_safe"])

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
                    comps["F01-upstream-unrelated-pub-add-20pkg"]["B_entity_symbol_cutoff_memo_vs_A_pkg_level_sema"]["wall_ms"]["median_delta_pct"],
                    -15.0,
                )

    def test_live_used_symbols_oracle(self) -> None:
        rep = verify_symbol_cutoff_and_cycle_oracle()
        self.assertTrue(rep["passed"])


if __name__ == "__main__":
    unittest.main()
