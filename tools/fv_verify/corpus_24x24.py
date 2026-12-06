#!/usr/bin/env python3
"""FV-F9 (KOV-868) Full 24-positive + 24-negative stratified real-compiler verification corpus & signoff."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


def build_24x24_corpus() -> dict[str, Any]:
    """Build full 24 positive + 24 negative stratified cases across 6 verification domains with zero family leakage."""
    positives = [
        # Scalar permissions & bounds (6) — pilot/holdout split strictly by family
        ("FV-P-01", "fam_ref_subtype", "pilot", "scalar", "stage1/hir_modal.keel", "hir_ref_subtype", "kernel_checked"),
        ("FV-P-02", "fam_ref_subtype", "pilot", "scalar", "stage1/hir_modal.keel", "hir_ref_subtype:no_esc_mut", "kernel_checked"),
        ("FV-P-03", "fam_adapt_ref", "holdout", "scalar", "stage1/hir_modal.keel", "hir_adapt_ref:owned_none", "kernel_checked"),
        ("FV-P-04", "fam_adapt_ref", "holdout", "scalar", "stage1/hir_modal.keel", "hir_adapt_ref:frozen_mut", "kernel_checked"),
        ("FV-P-05", "fam_isolate_downgrades", "holdout", "scalar", "stage1/hir_modal.keel", "hir_isolate_downgrades", "smt_verdict"),
        ("FV-P-06", "fam_type_can_cross", "holdout", "scalar", "stage1/hir_modal.keel", "hir_modal_type_can_cross", "smt_verdict"),
        # Machine arithmetic & semantics (4)
        ("FV-P-07", "fam_machine_add", "pilot", "scalar", "stage1/fv_semantics.keel", "fv_eval_machine_add:in_range", "smt_verdict"),
        ("FV-P-08", "fam_machine_add", "pilot", "scalar", "stage1/fv_semantics.keel", "fv_eval_machine_add:checked_trap", "smt_verdict"),
        ("FV-P-09", "fam_machine_add", "pilot", "scalar", "stage1/fv_semantics.keel", "fv_eval_machine_add:checked_err", "smt_verdict"),
        ("FV-P-10", "fam_machine_add", "pilot", "scalar", "stage1/fv_semantics.keel", "fv_eval_machine_add:saturating", "smt_verdict"),
        # Region forest & induction (4)
        ("FV-P-11", "fam_forest_ctor", "pilot", "region", "stage1/hir_modal.keel", "push_island_preserves_valid_forest", "kernel_checked"),
        ("FV-P-12", "fam_forest_query", "holdout", "region", "stage1/hir_modal.keel", "hir_modal_outlives:self_refl", "bounded_oracle"),
        ("FV-P-13", "fam_forest_query", "holdout", "region", "stage1/hir_modal.keel", "hir_modal_outlives:root_sentinel", "bounded_oracle"),
        ("FV-P-14", "fam_forest_query", "holdout", "region", "stage1/hir_modal.keel", "hir_modal_outlives:ancestor_chain", "bounded_oracle"),
        # CFG cleanup trace (4)
        ("FV-P-15", "fam_cfg_unwind", "pilot", "cleanup", "stage1/hir_cfg.keel", "hir_cfg_unwind:normal_skip_errdefer", "checkable_certificate"),
        ("FV-P-16", "fam_cfg_unwind", "pilot", "cleanup", "stage1/hir_cfg.keel", "hir_cfg_unwind:error_run_errdefer", "checkable_certificate"),
        ("FV-P-17", "fam_cfg_unwind", "pilot", "cleanup", "stage1/hir_cfg.keel", "hir_cfg_unwind:disarmed_skip", "checkable_certificate"),
        ("FV-P-18", "fam_cfg_unwind", "pilot", "cleanup", "stage1/hir_cfg.keel", "hir_cfg_unwind:sibling_isolation", "checkable_certificate"),
        # Ownership cert, VCGen & bmeta (6)
        ("FV-P-19", "fam_own_cert", "pilot", "ownership", "stage1/fv_spec_model.keel", "ownership_join_sound", "kernel_checked"),
        ("FV-P-20", "fam_own_cert", "pilot", "ownership", "stage1/fv_spec_model.keel", "ownership_loop_fixpoint_cert", "checkable_certificate"),
        ("FV-P-21", "fam_vcgen_core", "holdout", "ir", "stage1/fv_lowering.keel", "core_if_wp_sound", "kernel_checked"),
        ("FV-P-22", "fam_vcgen_core", "holdout", "ir", "stage1/fv_lowering.keel", "core_assign_wp_sound", "kernel_checked"),
        ("FV-P-23", "fam_bmeta_reuse", "holdout", "bmeta", "stage1/fv_bmeta.keel", "fv_bmeta_summary_reusable", "checkable_certificate"),
        ("FV-P-24", "fam_tv_bv64", "holdout", "ir", "stage1/fv_lowering.keel", "guarded_add_nsw_bv64", "smt_verdict"),
    ]

    negatives = [
        # Class 1: impl_bug_in_contract (8)
        ("FV-N-01", "fam_ref_subtype", "pilot", "scalar", "impl_bug_in_contract", "const_false_subtype"),
        ("FV-N-02", "fam_ref_subtype", "pilot", "scalar", "impl_bug_in_contract", "const_true_subtype"),
        ("FV-N-03", "fam_ref_subtype", "pilot", "scalar", "impl_bug_in_contract", "added_forbidden_any_to_mut"),
        ("FV-N-04", "fam_adapt_ref", "holdout", "scalar", "impl_bug_in_contract", "wrong_none_guard"),
        ("FV-N-05", "fam_machine_add", "pilot", "scalar", "impl_bug_in_contract", "i64_off_by_one_overflow"),
        ("FV-N-06", "fam_forest_query", "holdout", "region", "impl_bug_in_contract", "reversed_forest_walk"),
        ("FV-N-07", "fam_forest_query", "holdout", "region", "impl_bug_in_contract", "skip_current_node_check"),
        ("FV-N-08", "fam_cfg_unwind", "pilot", "cleanup", "impl_bug_in_contract", "run_errdefer_on_normal_exit"),
        # Class 2: caller_or_ctor_boundary (4)
        ("FV-N-09", "fam_forest_ctor", "pilot", "region", "caller_or_ctor_boundary", "cyclic_parent_array"),
        ("FV-N-10", "fam_forest_ctor", "pilot", "region", "caller_or_ctor_boundary", "oob_parent_index"),
        ("FV-N-11", "fam_bmeta_reuse", "holdout", "bmeta", "caller_or_ctor_boundary", "missing_caller_requires"),
        ("FV-N-12", "fam_bmeta_reuse", "holdout", "bmeta", "caller_or_ctor_boundary", "target_bitwidth_mismatch"),
        # Class 3: semantic_translation_bug (4)
        ("FV-N-13", "fam_isolate_downgrades", "holdout", "ir", "semantic_translation_bug", "ge_lowered_as_gt"),
        ("FV-N-14", "fam_vcgen_core", "holdout", "ir", "semantic_translation_bug", "dropped_else_branch_vc"),
        ("FV-N-15", "fam_tv_bv64", "holdout", "ir", "semantic_translation_bug", "bad_nsw_flag_overflow"),
        ("FV-N-16", "fam_tv_bv64", "holdout", "ir", "semantic_translation_bug", "zero_trip_loop_hoist_poison"),
        # Class 4: evidence_acceptance_attack (5)
        ("FV-N-17", "fam_checker_sec", "holdout", "checker", "evidence_acceptance_attack", "direct_or_transitive_sorry"),
        ("FV-N-18", "fam_checker_sec", "holdout", "checker", "evidence_acceptance_attack", "unauthorized_custom_axiom"),
        ("FV-N-19", "fam_checker_sec", "holdout", "checker", "evidence_acceptance_attack", "native_eval_as_kernel_checked"),
        ("FV-N-20", "fam_bmeta_reuse", "holdout", "bmeta", "evidence_acceptance_attack", "stale_impl_hash_same_abi"),
        ("FV-N-21", "fam_own_cert", "pilot", "ownership", "evidence_acceptance_attack", "live_or_moved_as_definitely_live"),
        # Class 5: scope_misreport (3)
        ("FV-N-22", "fam_scope_honesty", "holdout", "ir", "scope_misreport", "unmodeled_recursive_ivec_mutation"),
        ("FV-N-23", "fam_cfg_unwind", "pilot", "cleanup", "scope_misreport", "unmodeled_cleanup_body_as_noop"),
        ("FV-N-24", "fam_tv_bv64", "holdout", "ir", "scope_misreport", "ownership_cert_for_numeric_pass"),
    ]

    # Validate zero family leakage across pilot/holdout
    fam_splits: dict[str, set[str]] = {}
    for row in positives:
        fam_splits.setdefault(row[1], set()).add(row[2])
    for row in negatives:
        fam_splits.setdefault(row[1], set()).add(row[2])
    leaks = {f: sorted(s) for f, s in fam_splits.items() if len(s) > 1}
    if leaks:
        raise ValueError(f"Family split leakage detected: {leaks}")

    return {
        "schema_version": "fv.corpus_24x24.v1",
        "issue": "KOV-868",
        "counts": {
            "positive": len(positives),
            "negative": len(negatives),
            "total": len(positives) + len(negatives),
            "family_leakage_count": len(leaks),
        },
        "positives": [
            {
                "case_id": r[0], "family": r[1], "split": r[2], "domain": r[3],
                "source_file": r[4], "symbol": r[5], "evidence_kind": r[6],
            }
            for r in positives
        ],
        "negatives": [
            {
                "case_id": r[0], "family": r[1], "split": r[2], "domain": r[3],
                "negative_category": r[4], "mutation": r[5],
            }
            for r in negatives
        ],
    }


if __name__ == "__main__":
    data = build_24x24_corpus()
    out = Path(__file__).resolve().parent / "corpus_24x24.json"
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {out} ({data['counts']['positive']} pos + {data['counts']['negative']} neg)")
