import unittest
from pathlib import Path

import z3

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r2_corpus.independent_oracle import (
    HIR_REF_ANY,
    HIR_REF_FROZEN,
    HIR_REF_MUT,
    HIR_REF_NONE,
    HIR_REF_TEMP_RO,
    VALID_REF_TAGS,
    oracle_adapt_ref,
    oracle_ref_subtype,
    verify_counterexample_in_contract,
)
from research.trv_formal_verif.r4_lowering.keel_extractor import extract_function_from_keel
from research.trv_formal_verif.r4_lowering.vc_gen import (
    differential_check_ir_vs_oracle,
    solve_equivalence_z3,
)


def _z3_allowed_ref_subtype(v: dict[str, z3.ExprRef]) -> z3.BoolRef:
    a, e = v["actual"], v["expected"]
    return z3.Or(
        a == e,
        z3.And(e == HIR_REF_ANY, z3.Or(a == HIR_REF_MUT, a == HIR_REF_FROZEN, a == HIR_REF_TEMP_RO)),
    )


def _z3_spec_adapt_ref(v: dict[str, z3.ExprRef]) -> z3.ExprRef:
    r, f = v["receiver"], v["field"]
    return z3.If(
        f == HIR_REF_NONE,
        z3.IntVal(HIR_REF_NONE),
        z3.If(
            r == HIR_REF_TEMP_RO,
            z3.IntVal(HIR_REF_TEMP_RO),
            z3.If(
                r == HIR_REF_ANY,
                z3.IntVal(HIR_REF_ANY),
                z3.If(z3.And(r == HIR_REF_FROZEN, f == HIR_REF_MUT), z3.IntVal(HIR_REF_FROZEN), f),
            ),
        ),
    )


class TestTrvR4Lowering(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_extract_and_z3_prove_real_hir_ref_subtype(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_ref_subtype")
        self.assertTrue(ext.coverage.complete)
        self.assertEqual(ext.line_start, 124)
        assert ext.ir is not None

        # Differential check against R2 independent oracle across all 25 pairs
        all_inputs = [{"actual": a, "expected": e} for a in VALID_REF_TAGS for e in VALID_REF_TAGS]
        mismatches = differential_check_ir_vs_oracle(
            ext.ir, all_inputs, lambda d: oracle_ref_subtype(d["actual"], d["expected"])
        )
        self.assertEqual(mismatches, [])

        # Z3 exact biconditional equivalence proof
        res = solve_equivalence_z3(
            ext,
            lambda v: z3.And(v["actual"] >= 0, v["actual"] <= 4, v["expected"] >= 0, v["expected"] <= 4),
            _z3_allowed_ref_subtype,
        )
        self.assertEqual(res.verdict, Verdict.PROVED)
        self.assertEqual(res.verification_level, VerificationLevel.SMT_VERDICT)

    def test_extract_and_z3_prove_real_hir_adapt_ref(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_adapt_ref")
        self.assertTrue(ext.coverage.complete)
        self.assertEqual(ext.line_start, 129)
        assert ext.ir is not None

        all_inputs = [{"receiver": r, "field": f} for r in VALID_REF_TAGS for f in VALID_REF_TAGS]
        mismatches = differential_check_ir_vs_oracle(
            ext.ir, all_inputs, lambda d: oracle_adapt_ref(d["receiver"], d["field"])
        )
        self.assertEqual(mismatches, [])

        res = solve_equivalence_z3(
            ext,
            lambda v: z3.And(v["receiver"] >= 0, v["receiver"] <= 4, v["field"] >= 0, v["field"] <= 4),
            _z3_spec_adapt_ref,
        )
        self.assertEqual(res.verdict, Verdict.PROVED)
        self.assertEqual(res.verification_level, VerificationLevel.SMT_VERDICT)

    def test_mutants_refuted_with_valid_counterexamples(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_ref_subtype")
        for bad_ir in ({"op": "const_bool", "value": False}, {"op": "const_bool", "value": True}):
            res = solve_equivalence_z3(
                ext,
                lambda v: z3.And(v["actual"] >= 0, v["actual"] <= 4, v["expected"] >= 0, v["expected"] <= 4),
                _z3_allowed_ref_subtype,
                override_ir=bad_ir,
            )
            self.assertEqual(res.verdict, Verdict.REFUTED)
            assert res.counterexample is not None
            ok, _ = verify_counterexample_in_contract({"kind": "ref_pair"}, res.counterexample, res.verdict.value)
            self.assertTrue(ok)

    def test_semantic_translation_bug_ge_to_gt_caught_by_differential_and_z3(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_isolate_downgrades")
        self.assertTrue(ext.coverage.complete)
        # Inject semantic translation bug: `base >= 0` wrongly lowered as `base > 0`
        buggy_ir = {
            "op": "and",
            "left": {"op": "and", "left": {"op": "==", "left": {"op": "var", "name": "kind"}, "right": {"op": "const_int", "value": HIR_REF_MUT}},
                     "right": {"op": ">", "left": {"op": "var", "name": "base"}, "right": {"op": "const_int", "value": 0}}},
            "right": {"op": "<", "left": {"op": "var", "name": "binding"}, "right": {"op": "var", "name": "base"}},
        }
        res = solve_equivalence_z3(
            ext,
            lambda v: z3.And(v["kind"] >= 0, v["kind"] <= 4, v["base"] >= -2, v["base"] <= 2, v["binding"] >= -2, v["binding"] <= 2),
            lambda v: z3.And(v["kind"] == HIR_REF_MUT, v["base"] >= 0, v["binding"] < v["base"]),
            override_ir=buggy_ir,
        )
        self.assertEqual(res.verdict, Verdict.REFUTED)
        assert res.counterexample is not None
        self.assertEqual(res.counterexample["base"], 0)

    def test_unmodeled_function_reports_unsupported_never_proved(self) -> None:
        ext = extract_function_from_keel(self.repo_root, "stage1/hir_modal.keel", "hir_modal_type_facts")
        self.assertFalse(ext.coverage.complete)
        self.assertGreater(len(ext.coverage.unmodeled_constructs), 0)
        res = solve_equivalence_z3(ext, lambda v: z3.BoolVal(True), lambda v: z3.IntVal(0))
        self.assertEqual(res.verdict, Verdict.UNSUPPORTED)
        self.assertEqual(res.verification_level, VerificationLevel.UNSUPPORTED)


if __name__ == "__main__":
    unittest.main()
