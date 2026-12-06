#!/usr/bin/env python3
"""TRV-R11 (KOV-853) local KIR/LLVM translation validation pilot (Z3 BV64 refinement & Fact-kind gate)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import z3

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict


@dataclass(frozen=True)
class SourceFact:
    fact_id: str
    fact_kind: str  # "numeric_range" | "ownership_state" | "context_invariance"
    digest: str
    payload: dict[str, Any]


def verify_fact_consumer_match(consumer: str, fact: SourceFact, expected_digest: str) -> tuple[bool, str]:
    """Enforce Fact-type vs consumer match: ownership certs NEVER authorize numeric check deletion."""
    if fact.digest != expected_digest:
        return False, "fact_identity_digest_mismatch"
    allowed_kinds = {
        "ProveIntegerChecksPass": "numeric_range",
        "HoistContextLookupPass": "context_invariance",
    }
    req = allowed_kinds.get(consumer)
    if req is None:
        return False, f"unsupported_consumer:{consumer}"
    if fact.fact_kind != req:
        return False, f"fact_kind_mismatch:{fact.fact_kind}_cannot_authorize_{consumer}"
    return True, "ok"


def verify_llvm_add_nsw_refinement_bv64(
    has_numeric_precondition: bool,
    inject_bad_nsw: bool = False,
) -> dict[str, Any]:
    """Z3 BV64 refinement check for `add i64 %x, 1` -> `add nsw i64 %x, 1`.

    Target refines Source iff whenever Source is non-poison, Target is non-poison and equal.
    `add nsw` produces poison when signed overflow occurs (`x == INT64_MAX`).
    """
    x = z3.BitVec("x", 64)
    i64_max = z3.BitVecVal((1 << 63) - 1, 64)
    s = z3.Solver()
    if has_numeric_precondition and not inject_bad_nsw:
        # Fact guarantees x < INT64_MAX (signed)
        s.add(x < i64_max)
    # Target poison condition for `add nsw x, 1`: x == INT64_MAX
    target_poison = x == i64_max
    s.add(target_poison)
    res = s.check()
    if res == z3.unsat:
        return {
            "verdict": Verdict.PROVED.value,
            "verification_level": VerificationLevel.SMT_VERDICT.value,
            "scope": "local_ir_refinement_only_not_end_to_end_codegen",
            "counterexample": None,
        }
    m = s.model()
    return {
        "verdict": Verdict.REFUTED.value,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
        "scope": "local_ir_refinement_only_not_end_to_end_codegen",
        "counterexample": {"x_u64": m.eval(x).as_long()},
    }


def verify_hoist_zero_trip_loop_poison(hoist_without_guard: bool) -> dict[str, Any]:
    """Check loop-invariant hoisting when trip count N == 0: unguarded hoist introduces poison on zero-trip!"""
    n = z3.Int("trip_count")
    x = z3.BitVec("x", 64)
    i64_max = z3.BitVecVal((1 << 63) - 1, 64)
    s = z3.Solver()
    s.add(n >= 0)
    source_poison = z3.And(n > 0, x == i64_max)
    target_poison = (x == i64_max) if hoist_without_guard else z3.And(n > 0, x == i64_max)
    # Violation: Target is poison when Source is NOT poison
    s.add(z3.And(z3.Not(source_poison), target_poison))
    res = s.check()
    if res == z3.unsat:
        return {"verdict": Verdict.PROVED.value, "counterexample": None}
    m = s.model()
    return {
        "verdict": Verdict.REFUTED.value,
        "counterexample": {"trip_count": m.eval(n).as_long(), "x_u64": m.eval(x).as_long()},
    }


def run_tv_pilot() -> dict[str, Any]:
    num_fact = SourceFact("F-NUM-1", "numeric_range", "digest_ok", {"ub": "INT64_MAX - 1"})
    own_fact = SourceFact("F-OWN-1", "ownership_state", "digest_ok", {"state": "LIVE"})

    ok_match, _ = verify_fact_consumer_match("ProveIntegerChecksPass", num_fact, "digest_ok")
    bad_kind, bad_kind_reason = verify_fact_consumer_match("ProveIntegerChecksPass", own_fact, "digest_ok")
    bad_digest, bad_digest_reason = verify_fact_consumer_match("ProveIntegerChecksPass", num_fact, "stale_digest")

    return {
        "issue": "KOV-853",
        "alive2_available": False,
        "positive": {
            "fact_consumer_match": ok_match,
            "guarded_add_nsw_bv64": verify_llvm_add_nsw_refinement_bv64(True, False)["verdict"],
            "guarded_hoist_zero_trip": verify_hoist_zero_trip_loop_poison(False)["verdict"],
        },
        "negative": {
            "bad_nsw_overflow": verify_llvm_add_nsw_refinement_bv64(True, True)["verdict"],
            "missing_precondition": verify_llvm_add_nsw_refinement_bv64(False, False)["verdict"],
            "zero_trip_loop_poison": verify_hoist_zero_trip_loop_poison(True)["verdict"],
            "ownership_fact_rejected_for_numeric_pass": (not bad_kind, bad_kind_reason),
            "stale_fact_digest_rejected": (not bad_digest, bad_digest_reason),
        },
    }
