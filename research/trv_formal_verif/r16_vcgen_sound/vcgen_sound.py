#!/usr/bin/env python3
"""TRV-R16 (KOV-858) mechanized Z3 soundness proofs for minimal core VCGen rules & bridge comparison."""

from __future__ import annotations

from typing import Any

import z3

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict


def prove_vcgen_sound_if_rule_z3(drop_else_obligation: bool = False) -> dict[str, Any]:
    """Mechanized Z3 proof of WP soundness for core `if c then s1 else s2`:
    For arbitrary state x, predicate Q(res), cond c(x), branch results t(x), e(x):
      WP(if c then t else e, Q)(x) := (c(x) -> Q(t(x))) /\\ (~c(x) -> Q(e(x)))
      Eval(if c then t else e)(x) := ite(c(x), t(x), e(x))
    Theorem: WP(if, Q)(x) -> Q(Eval(if)(x)).
    If `drop_else_obligation=True` (unsound VCGen bug), Z3 produces a counterexample!
    """
    x = z3.Int("x")
    c = z3.Function("cond", z3.IntSort(), z3.BoolSort())
    t = z3.Function("then_res", z3.IntSort(), z3.IntSort())
    e = z3.Function("else_res", z3.IntSort(), z3.IntSort())
    Q = z3.Function("post_Q", z3.IntSort(), z3.BoolSort())

    if drop_else_obligation:
        wp = z3.Implies(c(x), Q(t(x)))  # BUG: omitted else branch VC!
    else:
        wp = z3.And(z3.Implies(c(x), Q(t(x))), z3.Implies(z3.Not(c(x)), Q(e(x))))

    eval_res = z3.If(c(x), t(x), e(x))
    s = z3.Solver()
    s.add(wp)
    s.add(z3.Not(Q(eval_res)))
    res = s.check()
    return {
        "rule": "core_if_wp_soundness",
        "dropped_else_mutant": drop_else_obligation,
        "verdict": Verdict.PROVED.value if res == z3.unsat else Verdict.REFUTED.value,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
    }


def prove_vcgen_sound_assign_rule_z3() -> dict[str, Any]:
    """Mechanized Z3 proof of WP soundness for core `let y = rhs(x); return body(y)`."""
    x = z3.Int("x")
    rhs = z3.Function("rhs", z3.IntSort(), z3.IntSort())
    body = z3.Function("body", z3.IntSort(), z3.IntSort())
    Q = z3.Function("post_Q", z3.IntSort(), z3.BoolSort())

    wp = Q(body(rhs(x)))
    eval_res = body(rhs(x))
    s = z3.Solver()
    s.add(wp)
    s.add(z3.Not(Q(eval_res)))
    res = s.check()
    return {
        "rule": "core_assign_wp_soundness",
        "verdict": Verdict.PROVED.value if res == z3.unsat else Verdict.REFUTED.value,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
    }


def demonstrate_shared_frontend_common_mode_bug() -> dict[str, Any]:
    """Show why `vcgen_sound` alone cannot catch a shared parser bug (`<=` parsed as `<` in both
    compiler and verifier), whereas an independent mathematical oracle DOES catch it."""
    # Both shared-frontend AST and VCGen see `x < 0` instead of intended `x <= 0`
    def shared_frontend_buggy(x: int) -> bool:
        return x < 0

    def independent_spec(x: int) -> bool:
        return x <= 0

    # At x == 0: shared frontend agrees with itself, but diverges from independent spec
    caught_by_independent_oracle = shared_frontend_buggy(0) != independent_spec(0)
    return {
        "scenario": "shared_frontend_common_mode_le_to_lt",
        "caught_by_self_consistent_vcgen": False,
        "caught_by_independent_oracle": caught_by_independent_oracle,
        "witness_input": {"x": 0},
    }


def run_r16_bridge_study() -> dict[str, Any]:
    return {
        "issue": "KOV-858",
        "mechanized_rule_proofs": {
            "if_rule_sound": prove_vcgen_sound_if_rule_z3(False),
            "if_rule_missing_else_mutant": prove_vcgen_sound_if_rule_z3(True),
            "assign_rule_sound": prove_vcgen_sound_assign_rule_z3(),
        },
        "common_mode_bug_demo": demonstrate_shared_frontend_common_mode_bug(),
        "strategy_comparison": {
            "A_trusted_extractor_plus_differential": {"tcb": "extractor+oracle", "maintenance": "low"},
            "B_per_rule_translation_certificate": {"tcb": "small_cert_checker", "maintenance": "medium"},
            "C_small_core_vcgen_sound": {"tcb": "source_to_core_parser_only", "maintenance": "medium_high"},
        },
        "remaining_tcb": ["source_to_core_parser", "z3_5_4_1", "llvm_backend_codegen"],
        "adr_decision": "Adopt",
        "adr_summary": "Adopt hybrid (C) small-core vcgen_sound + (A) independent differential oracle for FV-F5.",
    }
