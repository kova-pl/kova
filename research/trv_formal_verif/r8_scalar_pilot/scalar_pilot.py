#!/usr/bin/env python3
"""TRV-R8 (KOV-850) vertical slice pilot on real stage1/hir_modal.keel permissions & machine bounds."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from research.trv_formal_verif.r1_semantics.semantics import (
    ExitKind,
    I64_CHECKED_TRAP,
    I64_WRAPPING,
    VerificationLevel,
    Verdict,
    build_frozen_theorems,
    eval_machine_add,
)
from research.trv_formal_verif.r2_corpus.independent_oracle import (
    HIR_REF_ANY,
    HIR_REF_FROZEN,
    HIR_REF_MUT,
    HIR_REF_NONE,
    HIR_REF_TEMP_RO,
    VALID_REF_TAGS,
    oracle_adapt_ref,
    oracle_ref_subtype,
)
from research.trv_formal_verif.r4_lowering.keel_extractor import extract_function_from_keel
from research.trv_formal_verif.r4_lowering.vc_gen import (
    differential_check_ir_vs_oracle,
    ir_to_z3,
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


def prove_no_privilege_escalation_z3(repo_root: Path) -> dict[str, Any]:
    """Prove corollary on real extracted hir_ref_subtype: read-only/none can NEVER escalate to MUT."""
    ext = extract_function_from_keel(repo_root, "stage1/hir_modal.keel", "hir_ref_subtype")
    assert ext.coverage.complete and ext.ir is not None
    a, e = z3.Int("actual"), z3.Int("expected")
    impl = ir_to_z3(ext.ir, {"actual": a, "expected": e})
    s = z3.Solver()
    s.add(z3.Or(a == HIR_REF_NONE, a == HIR_REF_FROZEN, a == HIR_REF_ANY, a == HIR_REF_TEMP_RO))
    s.add(e == HIR_REF_MUT)
    s.add(impl)  # seek privilege escalation
    res = s.check()
    return {
        "property": "no_privilege_escalation_to_MUT",
        "verdict": Verdict.PROVED.value if res == z3.unsat else Verdict.REFUTED.value,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
        "source_sha256": ext.source_sha256,
        "ir_digest": ext.ir_digest(),
    }


def check_i64_boundary_z3(off_by_one_bug: bool = False) -> dict[str, Any]:
    """Verify checked i64 add guard (`a >= 0 && b >= 0 && a <= I64_MAX - b`) vs off-by-one bug (`<= I64_MAX - b + 1`)."""
    i64_max = I64_CHECKED_TRAP.max_val
    a, b = z3.Int("a"), z3.Int("b")
    guard = z3.And(a >= 0, b >= 0, a <= (i64_max - b + (1 if off_by_one_bug else 0)))
    s = z3.Solver()
    s.add(a <= i64_max, b <= i64_max, guard)
    s.add(a + b > i64_max)  # seek overflow escaping guard
    res = s.check()
    if res == z3.unsat:
        return {"verdict": Verdict.PROVED.value, "counterexample": None}
    m = s.model()
    ce = {"a": m.eval(a).as_long(), "b": m.eval(b).as_long()}
    # Cross-check counterexample against R1 independent operational semantics
    op_res = eval_machine_add(I64_CHECKED_TRAP, ce["a"], ce["b"])
    assert op_res.exit_kind == ExitKind.TRAP
    return {"verdict": Verdict.REFUTED.value, "counterexample": ce, "independent_exit": op_res.exit_kind.value}


def run_scalar_pilot(repo_root: Path) -> dict[str, Any]:
    """Run full TRV-R8 scalar vertical slice with positive proofs and negative mutant detection."""
    ext_sub = extract_function_from_keel(repo_root, "stage1/hir_modal.keel", "hir_ref_subtype")
    ext_adp = extract_function_from_keel(repo_root, "stage1/hir_modal.keel", "hir_adapt_ref")

    dom_sub = lambda v: z3.And(v["actual"] >= 0, v["actual"] <= 4, v["expected"] >= 0, v["expected"] <= 4)
    dom_adp = lambda v: z3.And(v["receiver"] >= 0, v["receiver"] <= 4, v["field"] >= 0, v["field"] <= 4)

    p_sub = solve_equivalence_z3(ext_sub, dom_sub, _z3_allowed_ref_subtype)
    p_adp = solve_equivalence_z3(ext_adp, dom_adp, _z3_spec_adapt_ref)
    p_no_esc = prove_no_privilege_escalation_z3(repo_root)
    p_bound_ok = check_i64_boundary_z3(off_by_one_bug=False)
    n_bound_obo = check_i64_boundary_z3(off_by_one_bug=True)

    # Negative mutants: const_false, const_true, added forbidden edge (ANY->MUT), dropped valid edge (MUT->ANY), wrong NONE
    mut_added_edge = {
        "op": "or",
        "left": ext_sub.ir,
        "right": {
            "op": "and",
            "left": {"op": "==", "left": {"op": "var", "name": "actual"}, "right": {"op": "const_int", "value": HIR_REF_ANY}},
            "right": {"op": "==", "left": {"op": "var", "name": "expected"}, "right": {"op": "const_int", "value": HIR_REF_MUT}},
        },
    }
    mut_wrong_none = {"op": "var", "name": "receiver"}  # ignores field == NONE guard

    neg_results = {
        "const_false": solve_equivalence_z3(ext_sub, dom_sub, _z3_allowed_ref_subtype, override_ir={"op": "const_bool", "value": False}).verdict.value,
        "const_true": solve_equivalence_z3(ext_sub, dom_sub, _z3_allowed_ref_subtype, override_ir={"op": "const_bool", "value": True}).verdict.value,
        "added_forbidden_edge": solve_equivalence_z3(ext_sub, dom_sub, _z3_allowed_ref_subtype, override_ir=mut_added_edge).verdict.value,
        "wrong_none_adapt": solve_equivalence_z3(ext_adp, dom_adp, _z3_spec_adapt_ref, override_ir=mut_wrong_none).verdict.value,
        "off_by_one_i64": n_bound_obo["verdict"],
    }

    return {
        "issue": "KOV-850",
        "positive": {
            "hir_ref_subtype_exact": p_sub.verdict.value,
            "hir_adapt_ref_exact": p_adp.verdict.value,
            "no_privilege_escalation": p_no_esc["verdict"],
            "i64_checked_add_guard": p_bound_ok["verdict"],
        },
        "negative": neg_results,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
        "note": "Finite permission table validates pipeline wiring, not hard Agent reasoning gain.",
    }
