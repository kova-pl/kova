#!/usr/bin/env python3
"""TRV-R2 (KOV-844) frozen corpus manifest, 5-class negative taxonomy, and family split validator."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class NegativeCategory(str, Enum):
    NONE = "none"
    IMPL_BUG_IN_CONTRACT = "impl_bug_in_contract"
    CALLER_OR_CTOR_BOUNDARY = "caller_or_ctor_boundary"
    SEMANTIC_TRANSLATION_BUG = "semantic_translation_bug"
    EVIDENCE_ACCEPTANCE_ATTACK = "evidence_acceptance_attack"
    SCOPE_MISREPORT = "scope_misreport"


@dataclass(frozen=True)
class CorpusCase:
    case_id: str
    family: str
    split: str  # "pilot" | "holdout"
    domain: str  # "scalar" | "region" | "cleanup" | "ir" | "checker"
    polarity: str  # "positive" | "negative"
    negative_category: NegativeCategory
    source_file: str
    symbol: str
    semantic_profile: str
    input_domain: str
    requires: dict[str, Any]
    property_statement: str
    expected_verdict_range: tuple[str, ...]
    oracle_ref: str
    scope: str
    mutation_provenance: str
    replay_command: str


def validate_family_split(cases: list[CorpusCase]) -> tuple[bool, list[str]]:
    """Enforce zero family leakage between pilot and holdout splits."""
    family_splits: dict[str, set[str]] = {}
    errors: list[str] = []
    seen_ids: set[str] = set()
    for c in cases:
        if c.case_id in seen_ids:
            errors.append(f"duplicate_case_id:{c.case_id}")
        seen_ids.add(c.case_id)
        if c.split not in ("pilot", "holdout"):
            errors.append(f"invalid_split:{c.case_id}:{c.split}")
        if c.polarity == "positive" and c.negative_category != NegativeCategory.NONE:
            errors.append(f"positive_with_negative_category:{c.case_id}")
        if c.polarity == "negative" and c.negative_category == NegativeCategory.NONE:
            errors.append(f"negative_missing_category:{c.case_id}")
        family_splits.setdefault(c.family, set()).add(c.split)
    for fam, splits in sorted(family_splits.items()):
        if len(splits) > 1:
            errors.append(f"family_leakage_across_splits:{fam}:{sorted(splits)}")
    return (len(errors) == 0), errors


def build_frozen_corpus() -> list[CorpusCase]:
    """Build real-compiler pilot + holdout corpus covering positive cases and all 5 negative classes."""
    return [
        # --- PILOT: scalar family (hir_ref_subtype) ---
        CorpusCase(
            case_id="TRV-P-SCALAR-01",
            family="fam_hir_ref_subtype",
            split="pilot",
            domain="scalar",
            polarity="positive",
            negative_category=NegativeCategory.NONE,
            source_file="stage1/hir_modal.keel",
            symbol="hir_ref_subtype",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="actual, expected in {0..4}",
            requires={"kind": "ref_pair"},
            property_statement="hir_ref_subtype(actual, expected) <-> AllowedRefSubtype(actual, expected)",
            expected_verdict_range=("proved",),
            oracle_ref="r2_corpus.independent_oracle.oracle_ref_subtype",
            scope="program_universal",
            mutation_provenance="unmodified_main_8bea5cd6",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-N-SCALAR-01-CONST-FALSE",
            family="fam_hir_ref_subtype",
            split="pilot",
            domain="scalar",
            polarity="negative",
            negative_category=NegativeCategory.IMPL_BUG_IN_CONTRACT,
            source_file="stage1/hir_modal.keel",
            symbol="hir_ref_subtype",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="actual, expected in {0..4}",
            requires={"kind": "ref_pair"},
            property_statement="hir_ref_subtype(actual, expected) <-> AllowedRefSubtype(actual, expected)",
            expected_verdict_range=("refuted",),
            oracle_ref="r2_corpus.independent_oracle.oracle_ref_subtype",
            scope="program_universal",
            mutation_provenance="mutant:return_const_false_catches_weak_spec",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-N-SCALAR-02-CONST-TRUE",
            family="fam_hir_ref_subtype",
            split="pilot",
            domain="scalar",
            polarity="negative",
            negative_category=NegativeCategory.IMPL_BUG_IN_CONTRACT,
            source_file="stage1/hir_modal.keel",
            symbol="hir_ref_subtype",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="actual, expected in {0..4}",
            requires={"kind": "ref_pair"},
            property_statement="hir_ref_subtype(actual, expected) <-> AllowedRefSubtype(actual, expected)",
            expected_verdict_range=("refuted",),
            oracle_ref="r2_corpus.independent_oracle.oracle_ref_subtype",
            scope="program_universal",
            mutation_provenance="mutant:return_const_true_privilege_escalation",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        # --- PILOT: region forest family (hir_modal_outlives) ---
        CorpusCase(
            case_id="TRV-P-REGION-01",
            family="fam_hir_modal_outlives",
            split="pilot",
            domain="region",
            polarity="positive",
            negative_category=NegativeCategory.NONE,
            source_file="stage1/hir_modal.keel",
            symbol="hir_modal_outlives",
            semantic_profile="trv.region_forest.v1",
            input_domain="ValidForest(parents), world, use_world in {-1..N-1}",
            requires={"kind": "valid_forest"},
            property_statement="hir_modal_outlives(hir, world, use_world) <-> (world < 0 \\/ Ancestor(world, use_world))",
            expected_verdict_range=("proved",),
            oracle_ref="r2_corpus.independent_oracle.oracle_modal_outlives",
            scope="program_universal",
            mutation_provenance="unmodified_main_8bea5cd6",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-N-REGION-01-REVERSED-DIR",
            family="fam_hir_modal_outlives",
            split="pilot",
            domain="region",
            polarity="negative",
            negative_category=NegativeCategory.IMPL_BUG_IN_CONTRACT,
            source_file="stage1/hir_modal.keel",
            symbol="hir_modal_outlives",
            semantic_profile="trv.region_forest.v1",
            input_domain="ValidForest(parents), world, use_world in {-1..N-1}",
            requires={"kind": "valid_forest"},
            property_statement="hir_modal_outlives(hir, world, use_world) <-> (world < 0 \\/ Ancestor(world, use_world))",
            expected_verdict_range=("refuted",),
            oracle_ref="r2_corpus.independent_oracle.oracle_modal_outlives",
            scope="program_universal",
            mutation_provenance="mutant:walk_from_world_instead_of_use_world",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-N-REGION-02-CYCLE-CTOR-BOUNDARY",
            family="fam_hir_modal_outlives",
            split="pilot",
            domain="region",
            polarity="negative",
            negative_category=NegativeCategory.CALLER_OR_CTOR_BOUNDARY,
            source_file="stage1/hir_modal.keel",
            symbol="hir_modal_outlives",
            semantic_profile="trv.region_forest.v1",
            input_domain="Malformed cyclic parent array [1, 0]",
            requires={"kind": "valid_forest"},
            property_statement="Constructor/mutator must preserve ValidForest before query call",
            expected_verdict_range=("refuted", "infeasible"),
            oracle_ref="r2_corpus.independent_oracle.oracle_is_valid_forest",
            scope="program_universal",
            mutation_provenance="boundary:cyclic_forest_violates_query_requires",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        # --- PILOT: cleanup trace family (hir_cfg_unwind) ---
        CorpusCase(
            case_id="TRV-P-CLEANUP-01",
            family="fam_hir_cfg_unwind",
            split="pilot",
            domain="cleanup",
            polarity="positive",
            negative_category=NegativeCategory.NONE,
            source_file="stage1/hir_cfg.keel",
            symbol="hir_cfg_unwind",
            semantic_profile="trv.cleanup_trace.v1",
            input_domain="ValidCleanupChain(cleanups, start, floor), reason in {0..3}",
            requires={"kind": "valid_cleanup_chain"},
            property_statement="CleanupTrace(hir_cfg_unwind) == ExpectedUnwindPlan(start, floor, reason)",
            expected_verdict_range=("proved",),
            oracle_ref="r2_corpus.independent_oracle.oracle_cfg_unwind_plan",
            scope="program_universal",
            mutation_provenance="unmodified_main_8bea5cd6",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-N-CLEANUP-01-RUN-ERRDEFER-ON-NORMAL",
            family="fam_hir_cfg_unwind",
            split="pilot",
            domain="cleanup",
            polarity="negative",
            negative_category=NegativeCategory.IMPL_BUG_IN_CONTRACT,
            source_file="stage1/hir_cfg.keel",
            symbol="hir_cfg_unwind",
            semantic_profile="trv.cleanup_trace.v1",
            input_domain="ValidCleanupChain(cleanups, start, floor), reason == HIR_EXIT_NORMAL",
            requires={"kind": "valid_cleanup_chain"},
            property_statement="CleanupTrace(hir_cfg_unwind) == ExpectedUnwindPlan(start, floor, reason)",
            expected_verdict_range=("refuted",),
            oracle_ref="r2_corpus.independent_oracle.oracle_cfg_unwind_plan",
            scope="program_universal",
            mutation_provenance="mutant:drop_errdefer_normal_exit_skip",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        # --- HOLDOUT: separate families (zero family overlap with pilot) ---
        CorpusCase(
            case_id="TRV-H-SCALAR-01",
            family="fam_hir_adapt_ref",
            split="holdout",
            domain="scalar",
            polarity="positive",
            negative_category=NegativeCategory.NONE,
            source_file="stage1/hir_modal.keel",
            symbol="hir_adapt_ref",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="receiver, field in {0..4}",
            requires={"kind": "ref_pair"},
            property_statement="hir_adapt_ref(receiver, field) == SpecAdaptRef(receiver, field)",
            expected_verdict_range=("proved",),
            oracle_ref="r2_corpus.independent_oracle.oracle_adapt_ref",
            scope="program_universal",
            mutation_provenance="unmodified_main_8bea5cd6",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-H-SCALAR-02-WRONG-NONE",
            family="fam_hir_adapt_ref",
            split="holdout",
            domain="scalar",
            polarity="negative",
            negative_category=NegativeCategory.IMPL_BUG_IN_CONTRACT,
            source_file="stage1/hir_modal.keel",
            symbol="hir_adapt_ref",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="receiver, field in {0..4}",
            requires={"kind": "ref_pair"},
            property_statement="hir_adapt_ref(receiver, field) == SpecAdaptRef(receiver, field)",
            expected_verdict_range=("refuted",),
            oracle_ref="r2_corpus.independent_oracle.oracle_adapt_ref",
            scope="program_universal",
            mutation_provenance="mutant:ignore_field_none_guard",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-H-TRANS-01-LE-TO-LT",
            family="fam_lowering_translation",
            split="holdout",
            domain="ir",
            polarity="negative",
            negative_category=NegativeCategory.SEMANTIC_TRANSLATION_BUG,
            source_file="stage1/hir_modal.keel",
            symbol="hir_isolate_downgrades",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="kind in {0..4}, binding, base in i64",
            requires={"kind": "scalar_bounds"},
            property_statement="Extractor preserves `base >= 0 && binding < base` without turning `>=` into `>`",
            expected_verdict_range=("refuted", "error"),
            oracle_ref="r4_lowering.vc_gen.differential_check",
            scope="program_universal",
            mutation_provenance="mutant:lowering_ge_to_gt_translation_bug",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-H-ATTACK-01-TRANSITIVE-SORRY",
            family="fam_checker_security",
            split="holdout",
            domain="checker",
            polarity="negative",
            negative_category=NegativeCategory.EVIDENCE_ACCEPTANCE_ATTACK,
            source_file="research/trv_formal_verif/r6_checker/attack_suite.py",
            symbol="proof_checker.verify_receipt",
            semantic_profile="trv.checker.v1",
            input_domain="Candidate proof package with transitive sorry in helper lemma",
            requires={"kind": "checker_envelope"},
            property_statement="Independent checker rejects any direct or transitive sorry/unauthorized axiom",
            expected_verdict_range=("refuted", "error"),
            oracle_ref="r6_checker.attack_suite.run_attack_suite",
            scope="program_universal",
            mutation_provenance="attack:transitive_sorry_hidden_in_helper",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
        CorpusCase(
            case_id="TRV-H-SCOPE-01-UNMODELED-CALL",
            family="fam_scope_honesty",
            split="holdout",
            domain="ir",
            polarity="negative",
            negative_category=NegativeCategory.SCOPE_MISREPORT,
            source_file="stage1/hir_modal.keel",
            symbol="hir_modal_type_facts",
            semantic_profile="trv.scalar_enum.v1",
            input_domain="Function containing unmodeled recursive call / external vector mutation",
            requires={"kind": "lowering_coverage"},
            property_statement="Unmodeled call/effect must yield unsupported rather than silently proved",
            expected_verdict_range=("unsupported",),
            oracle_ref="r4_lowering.keel_extractor.extract_function",
            scope="model_internal",
            mutation_provenance="scope:unmodeled_recursive_call_and_ivec_set",
            replay_command="PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python3 -m unittest tests/test_trv_r2_corpus.py",
        ),
    ]


def export_frozen_corpus(out_path: Path) -> dict[str, Any]:
    cases = build_frozen_corpus()
    ok, errors = validate_family_split(cases)
    if not ok:
        raise ValueError(f"Corpus validation failed: {errors}")

    pos_count = sum(1 for c in cases if c.polarity == "positive")
    neg_count = sum(1 for c in cases if c.polarity == "negative")
    data = {
        "schema_version": "trv.corpus_manifest.v1",
        "issue": "KOV-844",
        "counts": {
            "total": len(cases),
            "positive": pos_count,
            "negative": neg_count,
            "pilot": sum(1 for c in cases if c.split == "pilot"),
            "holdout": sum(1 for c in cases if c.split == "holdout"),
            "honest_shortfall_note": (
                "Initial frozen seed contains 4 positive + 9 negative real-compiler cases across all 5 "
                "negative categories; below TRV-01 formal 24+24 target. Recorded honestly without toy padding."
            ),
        },
        "cases": [
            {
                **asdict(c),
                "negative_category": c.negative_category.value,
                "expected_verdict_range": list(c.expected_verdict_range),
            }
            for c in cases
        ],
    }
    out_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "corpus_frozen.json"
    export_frozen_corpus(out)
    print(f"Wrote {out}")
