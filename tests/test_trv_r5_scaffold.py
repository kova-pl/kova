import unittest
from pathlib import Path

import z3

from research.trv_formal_verif.r1_semantics.semantics import (
    VerificationLevel,
    Verdict,
    build_frozen_theorems,
)
from research.trv_formal_verif.r2_corpus.independent_oracle import (
    HIR_REF_ANY,
    HIR_REF_FROZEN,
    HIR_REF_MUT,
    HIR_REF_TEMP_RO,
)
from research.trv_formal_verif.r4_lowering.keel_extractor import extract_function_from_keel
from research.trv_formal_verif.r4_lowering.vc_gen import solve_equivalence_z3
from research.trv_formal_verif.r5_scaffold.lean_scaffold import (
    generate_forest_induction_scaffold,
    generate_scalar_scaffold,
    validate_scaffold_integrity,
)


class TestTrvR5Scaffold(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]
        self.theorems = {t.theorem_id: t for t in build_frozen_theorems()}

    def test_scalar_scaffold_discharges_without_llm_and_reports_honest_level(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_ref_subtype")
        z3_res = solve_equivalence_z3(
            ext,
            lambda v: z3.And(v["actual"] >= 0, v["actual"] <= 4, v["expected"] >= 0, v["expected"] <= 4),
            lambda v: z3.Or(
                v["actual"] == v["expected"],
                z3.And(
                    v["expected"] == HIR_REF_ANY,
                    z3.Or(v["actual"] == HIR_REF_MUT, v["actual"] == HIR_REF_FROZEN, v["actual"] == HIR_REF_TEMP_RO),
                ),
            ),
        )
        sc = generate_scalar_scaffold(self.theorems["THM-REF-SUBTYPE-EXACT"], ext, z3_res.verdict == Verdict.PROVED)
        self.assertEqual(sc.scaffold_only_verdict, Verdict.PROVED)
        self.assertEqual(sc.verification_level, VerificationLevel.SMT_VERDICT)
        self.assertEqual(len(sc.residual_holes), 0)
        self.assertEqual(sc.cost_metrics["llm_tokens_used"], 0)
        ok, errs = validate_scaffold_integrity(sc, sc.lean_source)
        self.assertTrue(ok, f"unexpected errs: {errs}")

    def test_forest_induction_scaffold_has_all_four_obligations(self) -> None:
        sc = generate_forest_induction_scaffold(self.theorems["THM-MODAL-OUTLIVES-FOREST"], "a" * 64)
        self.assertEqual(sc.template_kind, "forest_loop_induction")
        self.assertEqual(sc.verification_level, VerificationLevel.LEAN_SOURCE_GENERATED)
        self.assertEqual(sc.scaffold_only_verdict, Verdict.UNKNOWN)
        self.assertEqual(
            {h.obligation_kind for h in sc.holes},
            {"loop_init", "loop_preserve", "loop_exit", "loop_decreases"},
        )
        ok, errs = validate_scaffold_integrity(sc, sc.lean_source)
        self.assertTrue(ok, f"unexpected errs: {errs}")

    def test_negative_tampered_preamble_missing_path_and_weakened_invariant(self) -> None:
        sc = generate_forest_induction_scaffold(self.theorems["THM-MODAL-OUTLIVES-FOREST"], "b" * 64)
        # 1. Definition substitution / preamble tamper
        tampered = sc.lean_source.replace("acyclic : True", "acyclic : False")
        ok1, errs1 = validate_scaffold_integrity(sc, tampered)
        self.assertFalse(ok1)
        self.assertIn("frozen_preamble_tampered_or_definition_substituted", errs1)

        # 2. Missing exit obligation path
        dropped = sc.lean_source.replace("HOLE_BEGIN: hole_outlives_exit", "REMOVED")
        ok2, errs2 = validate_scaffold_integrity(sc, dropped)
        self.assertFalse(ok2)
        self.assertIn("missing_hole_delimiters:hole_outlives_exit", errs2)

        # 3. Weakened loop invariant
        weakened = sc.lean_source + "\n-- Inv(cursor) := True"
        ok3, errs3 = validate_scaffold_integrity(sc, weakened)
        self.assertFalse(ok3)
        self.assertIn("weakened_loop_invariant_rejected", errs3)


if __name__ == "__main__":
    unittest.main()
