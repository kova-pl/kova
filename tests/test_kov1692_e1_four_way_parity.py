#!/usr/bin/env python3
"""CI parity gate for KOV-1692: Deterministic E1 4-consumer semantic equivalence suite.

Cross-checks >= 40 deterministic `@pure @no_suspend` contracts/predicates across:
  - Independent Reference Oracle
  - ComptimeVM (`kova` compile-time evaluator)
  - Native Runtime (`kova` compiled binary)
  - Z3 (`QF_BV` + guarded `WD-VC`)
  - SMIR (`kova.smir.e1.v1`) -> TLC (or explicit `skipped_env` when Java/TLC is absent)
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
import shutil
import unittest

from tools.fv_verify import e1_four_way_parity as e1


ROOT = Path(__file__).resolve().parents[1]


class TestKov1692E1FourWayParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = e1.run_e1_parity_suite(repo_root=ROOT)

    def test_corpus_matrix_coverage_and_isolation(self) -> None:
        cases = e1.build_e1_corpus()
        self.assertGreaterEqual(len(cases), 40, "Expected at least 40 deterministic E1 cases")
        ids = [c.case_id for c in cases]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate E1 case_id detected")

        by_cat: dict[str, int] = {}
        for c in cases:
            by_cat[c.category] = by_cat.get(c.category, 0) + 1
        for required_cat in ("arith_wd_vc", "logic_control", "array_bounds", "negative_unsupported"):
            self.assertGreaterEqual(by_cat.get(required_cat, 0), 6, f"Category {required_cat} under-covered")

        # Architectural invariant: never reuse comptime_pir_vm as verification IR
        src = inspect.getsource(e1)
        self.assertNotIn("import comptime_pir_vm", src)
        self.assertNotIn("from comptime_pir_vm", src)

    def test_smir_lowering_and_tla_determinism(self) -> None:
        cases = e1.build_e1_corpus()
        valid = next(c for c in cases if c.case_id == "logic_and_short_circuit_div0_false")
        smir1 = e1.lower_to_smir(valid)
        smir2 = e1.lower_to_smir(valid)
        self.assertEqual(smir1["schema"], "kova.smir.e1.v1")
        self.assertEqual(smir1["smir_digest"], smir2["smir_digest"])
        tla1, cfg1 = e1.emit_tla_from_smir(valid, "M_det")
        tla2, cfg2 = e1.emit_tla_from_smir(valid, "M_det")
        self.assertEqual(tla1, tla2)
        self.assertEqual(cfg1, cfg2)
        self.assertIn("WDInvariant", cfg1)
        self.assertIn("ValueMatchesOracle", cfg1)

        neg = next(c for c in cases if c.category == "negative_unsupported")
        with self.assertRaises(e1.SmirUnsupported):
            e1.lower_to_smir(neg)

    def test_qfbv_without_wdvc_diverges(self) -> None:
        z3_bin = os.environ.get("Z3_BIN") or shutil.which("z3")
        if not z3_bin:
            self.skipTest("z3 binary not available on PATH")
        proof = e1.verify_qfbv_without_wdvc_diverges(z3_bin)
        self.assertTrue(proof["raw_qfbv_div0_is_neg1"], proof)
        self.assertTrue(proof["raw_qfbv_add_overflow_wraps_to_min"], proof)

    def test_explicit_skipped_env_when_tlc_absent(self) -> None:
        report = self.report
        if report["tlc_mode"] != "skipped_env":
            self.skipTest("TLC is available in this environment")
        self.assertTrue(report["passed"], report["mismatches"])
        self.assertEqual(report["llm_calls"], 0)
        self.assertFalse(report["reuses_comptime_pir_vm"])
        self.assertEqual(report["tlc_mode"], "skipped_env")
        self.assertEqual(report["tlc_executed_count"], 0)
        self.assertEqual(
            report["tlc_skipped_env_count"],
            report["valid_cases"] + report["trap_cases"],
        )
        # Negative/unsupported cases must still be explicitly rejected by SMIR lowering (not skipped_env)
        for row in report["results"]:
            if row["expected_kind"] == "unsupported":
                self.assertEqual(row["smir_tlc"]["status"], "unsupported", row)
            else:
                self.assertEqual(row["smir_tlc"]["status"], "skipped_env", row)
        self.assertEqual(report["valid_parity_pct"], 100.0)
        self.assertEqual(report["trap_parity_pct"], 100.0)
        self.assertEqual(report["negative_parity_pct"], 100.0)

    def test_full_four_way_parity_with_env_tlc(self) -> None:
        report = self.report
        self.assertTrue(report["passed"], report["mismatches"])
        self.assertEqual(report["valid_parity_pct"], 100.0)
        self.assertEqual(report["trap_parity_pct"], 100.0)
        self.assertEqual(report["negative_parity_pct"], 100.0)
        if report["tlc_mode"] == "executed":
            self.assertEqual(
                report["tlc_executed_count"],
                report["valid_cases"] + report["trap_cases"],
            )
            self.assertEqual(report["tlc_skipped_env_count"], 0)
        else:
            self.assertEqual(report["tlc_mode"], "skipped_env")
            self.assertGreater(report["tlc_skipped_env_count"], 0)


if __name__ == "__main__":
    unittest.main()
