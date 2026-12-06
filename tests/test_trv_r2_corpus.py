import json
import unittest
from pathlib import Path

from research.trv_formal_verif.r2_corpus.independent_oracle import (
    CleanupAction,
    HIR_EXIT_ERROR,
    HIR_EXIT_NORMAL,
    HIR_REF_ANY,
    HIR_REF_FROZEN,
    HIR_REF_MUT,
    HIR_REF_NONE,
    HIR_REF_TEMP_RO,
    HIR_STMT_DEFER,
    HIR_STMT_ERRDEFER,
    HIR_STMT_USING,
    VALID_REF_TAGS,
    oracle_adapt_ref,
    oracle_cfg_unwind_plan,
    oracle_is_valid_forest,
    oracle_modal_outlives,
    oracle_ref_subtype,
    verify_counterexample_in_contract,
)
from research.trv_formal_verif.r2_corpus.manifest import (
    NegativeCategory,
    build_frozen_corpus,
    validate_family_split,
)


class TestTrvR2CorpusAndOracles(unittest.TestCase):
    def test_family_split_has_zero_leakage_and_covers_all_5_negative_classes(self) -> None:
        cases = build_frozen_corpus()
        ok, errors = validate_family_split(cases)
        self.assertTrue(ok, f"split errors: {errors}")

        neg_cats = {c.negative_category for c in cases if c.polarity == "negative"}
        self.assertEqual(
            neg_cats,
            {
                NegativeCategory.IMPL_BUG_IN_CONTRACT,
                NegativeCategory.CALLER_OR_CTOR_BOUNDARY,
                NegativeCategory.SEMANTIC_TRANSLATION_BUG,
                NegativeCategory.EVIDENCE_ACCEPTANCE_ATTACK,
                NegativeCategory.SCOPE_MISREPORT,
            },
        )

    def test_independent_oracle_ref_subtype_rejects_const_false_and_const_true(self) -> None:
        all_pairs = [(a, e) for a in VALID_REF_TAGS for e in VALID_REF_TAGS]
        self.assertEqual(len(all_pairs), 25)
        truth = {pair: oracle_ref_subtype(*pair) for pair in all_pairs}
        # Constant-false misses valid pairs (e.g. MUT -> ANY)
        self.assertTrue(truth[(HIR_REF_MUT, HIR_REF_ANY)])
        # Constant-true allows privilege escalation (e.g. ANY -> MUT)
        self.assertFalse(truth[(HIR_REF_ANY, HIR_REF_MUT)])
        self.assertFalse(truth[(HIR_REF_NONE, HIR_REF_ANY)])

    def test_independent_oracle_adapt_ref_none_guard(self) -> None:
        # Owned value (field == NONE) must remain NONE even under TEMP_RO / ANY receiver
        for r in VALID_REF_TAGS:
            self.assertEqual(oracle_adapt_ref(r, HIR_REF_NONE), HIR_REF_NONE)
        self.assertEqual(oracle_adapt_ref(HIR_REF_FROZEN, HIR_REF_MUT), HIR_REF_FROZEN)
        self.assertEqual(oracle_adapt_ref(HIR_REF_TEMP_RO, HIR_REF_MUT), HIR_REF_TEMP_RO)

    def test_independent_oracle_forest_separates_query_bug_from_ctor_boundary(self) -> None:
        # Valid forest: 0 (root) <- 1 <- 2
        parents = [-1, 0, 1]
        self.assertTrue(oracle_is_valid_forest(parents))
        self.assertTrue(oracle_modal_outlives(parents, 0, 2))
        self.assertFalse(oracle_modal_outlives(parents, 2, 0))
        self.assertTrue(oracle_modal_outlives(parents, -1, 2))

        # Cyclic forest violates ValidForest precondition -> constructor/caller boundary, not query counterexample
        cyclic = [1, 0]
        self.assertFalse(oracle_is_valid_forest(cyclic))
        with self.assertRaises(ValueError):
            oracle_modal_outlives(cyclic, 0, 1)

        ok, reason = verify_counterexample_in_contract(
            {"kind": "valid_forest"},
            {"parents": cyclic, "world": 0, "use_world": 1},
            "refuted",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "counterexample_violates_valid_forest_requires")

        # unknown must never be counted as refuted
        ok_u, reason_u = verify_counterexample_in_contract(
            {"kind": "valid_forest"},
            {"parents": parents, "world": 0, "use_world": 2},
            "unknown",
        )
        self.assertFalse(ok_u)
        self.assertEqual(reason_u, "verdict_not_refuted:unknown")

    def test_independent_oracle_cfg_unwind_plan(self) -> None:
        cleanups = [
            CleanupAction(0, -1, HIR_STMT_USING, "u0"),
            CleanupAction(1, 0, HIR_STMT_ERRDEFER, "e1"),
            CleanupAction(2, 1, HIR_STMT_DEFER, "d2"),
        ]
        normal_plan = oracle_cfg_unwind_plan(cleanups, 2, -1, HIR_EXIT_NORMAL)
        self.assertEqual(normal_plan, [("CLEANUP", "d2"), ("CLEANUP", "u0"), ("END", "u0")])
        error_plan = oracle_cfg_unwind_plan(cleanups, 2, -1, HIR_EXIT_ERROR)
        self.assertEqual(
            error_plan,
            [("CLEANUP", "d2"), ("CLEANUP", "e1"), ("CLEANUP", "u0"), ("END", "u0")],
        )

    def test_frozen_corpus_json_exists_and_is_honest(self) -> None:
        path = Path(__file__).resolve().parents[1] / "research/trv_formal_verif/r2_corpus/corpus_frozen.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], "trv.corpus_manifest.v1")
        self.assertEqual(data["counts"]["total"], len(data["cases"]))
        self.assertIn("honest_shortfall_note", data["counts"])


if __name__ == "__main__":
    unittest.main()
