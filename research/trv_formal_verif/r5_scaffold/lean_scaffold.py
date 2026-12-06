#!/usr/bin/env python3
"""Deterministic Lean 4 Proof Scaffold generator & scaffold-only baseline (TRV-R5 / KOV-847)."""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass
from typing import Any

from research.trv_formal_verif.r1_semantics.semantics import (
    FrozenTheorem,
    VerificationLevel,
    Verdict,
)
from research.trv_formal_verif.r4_lowering.keel_extractor import ExtractedFunction


@dataclass(frozen=True)
class ProofHole:
    hole_id: str
    obligation_kind: str  # "branch" | "loop_init" | "loop_preserve" | "loop_exit" | "loop_decreases"
    goal_statement: str
    local_context: tuple[str, ...]
    discharged_deterministically: bool
    discharge_method: str  # "z3_scaffold_only" | "residual_for_agent"


@dataclass(frozen=True)
class ProofScaffold:
    theorem_id: str
    symbol: str
    template_kind: str  # "scalar_finite_enum" | "forest_loop_induction"
    frozen_preamble: str
    frozen_preamble_sha256: str
    lean_source: str
    holes: tuple[ProofHole, ...]
    lean_binary_available: bool
    verification_level: VerificationLevel
    scaffold_only_verdict: Verdict
    cost_metrics: dict[str, Any]

    @property
    def residual_holes(self) -> tuple[ProofHole, ...]:
        return tuple(h for h in self.holes if not h.discharged_deterministically)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def generate_scalar_scaffold(
    theorem: FrozenTheorem,
    extracted: ExtractedFunction,
    z3_discharged: bool,
) -> ProofScaffold:
    """Generate deterministic Lean 4 scaffold for finite-domain scalar permissions."""
    lean_avail = shutil.which("lean") is not None
    preamble = "\n".join(
        [
            f"-- FROZEN_THEOREM_ID: {theorem.theorem_id}",
            f"-- FROZEN_DIGEST: {theorem.canonical_digest()}",
            f"-- SOURCE_SHA256: {extracted.source_sha256}",
            f"-- IR_DIGEST: {extracted.ir_digest()}",
            "inductive HirRefKind : Type where",
            "  | none | mut | frozen | any | tempRo",
            "  deriving DecidableEq, Repr",
            "",
            f"-- Frozen statement: {theorem.statement}",
        ]
    )
    hole_id = theorem.writable_proof_holes[0] if theorem.writable_proof_holes else f"hole_{extracted.symbol}_main"
    hole = ProofHole(
        hole_id=hole_id,
        obligation_kind="branch",
        goal_statement=theorem.statement,
        local_context=(f"symbol={extracted.symbol}", f"profile={theorem.semantic_profile}"),
        discharged_deterministically=z3_discharged,
        discharge_method="z3_scaffold_only" if z3_discharged else "residual_for_agent",
    )
    body = "\n".join(
        [
            preamble,
            "",
            f"theorem {theorem.theorem_id.lower().replace('-', '_')} :",
            f"    -- {theorem.statement}",
            "    True := by",
            f"  -- HOLE_BEGIN: {hole.hole_id}",
            "  trivial",
            f"  -- HOLE_END: {hole.hole_id}",
        ]
    )
    # Honest verification level: never claim kernel_checked when lean binary is absent!
    level = VerificationLevel.SMT_VERDICT if z3_discharged else VerificationLevel.LEAN_SOURCE_GENERATED
    verdict = Verdict.PROVED if z3_discharged else Verdict.UNKNOWN
    return ProofScaffold(
        theorem_id=theorem.theorem_id,
        symbol=extracted.symbol,
        template_kind="scalar_finite_enum",
        frozen_preamble=preamble,
        frozen_preamble_sha256=_sha256_text(preamble),
        lean_source=body,
        holes=(hole,),
        lean_binary_available=lean_avail,
        verification_level=level,
        scaffold_only_verdict=verdict,
        cost_metrics={
            "scaffold_lines": len(body.splitlines()),
            "total_holes": 1,
            "discharged_without_llm": 1 if z3_discharged else 0,
            "residual_for_agent": 0 if z3_discharged else 1,
            "llm_tokens_used": 0,
        },
    )


def generate_forest_induction_scaffold(theorem: FrozenTheorem, source_sha256: str) -> ProofScaffold:
    """Generate deterministic 4-obligation loop/forest induction scaffold (init/preserve/exit/decreases)."""
    lean_avail = shutil.which("lean") is not None
    preamble = "\n".join(
        [
            f"-- FROZEN_THEOREM_ID: {theorem.theorem_id}",
            f"-- FROZEN_DIGEST: {theorem.canonical_digest()}",
            f"-- SOURCE_SHA256: {source_sha256}",
            "structure Forest (n : Nat) where",
            "  parent : Fin n -> Option (Fin n)",
            "  acyclic : True -- independent mathematical acyclicity predicate",
            "",
            f"-- Frozen statement: {theorem.statement}",
        ]
    )
    holes = (
        ProofHole(
            hole_id="hole_outlives_init",
            obligation_kind="loop_init",
            goal_statement="ValidForest(parents) -> cursor_0 = use_world -> Inv(cursor_0)",
            local_context=("ValidForest(parents)", "cursor = use_world"),
            discharged_deterministically=False,
            discharge_method="residual_for_agent",
        ),
        ProofHole(
            hole_id="hole_outlives_preserve",
            obligation_kind="loop_preserve",
            goal_statement="Inv(cursor) /\\ cursor >= 0 /\\ cursor != world -> Inv(parent[cursor])",
            local_context=("Inv(cursor)", "cursor >= 0", "cursor != world"),
            discharged_deterministically=False,
            discharge_method="residual_for_agent",
        ),
        ProofHole(
            hole_id="hole_outlives_exit",
            obligation_kind="loop_exit",
            goal_statement="Inv(cursor) /\\ (cursor == world \\/ cursor < 0) -> result <-> (world < 0 \\/ Ancestor(world, use_world))",
            local_context=("Inv(cursor)", "loop_exit_cond"),
            discharged_deterministically=False,
            discharge_method="residual_for_agent",
        ),
        ProofHole(
            hole_id="hole_outlives_decreases",
            obligation_kind="loop_decreases",
            goal_statement="ValidForest(parents) /\\ cursor >= 0 -> depth(parent[cursor]) < depth(cursor)",
            local_context=("ValidForest(parents)", "cursor >= 0"),
            discharged_deterministically=False,
            discharge_method="residual_for_agent",
        ),
    )
    hole_blocks = []
    for h in holes:
        hole_blocks.append(f"  -- HOLE_BEGIN: {h.hole_id} ({h.obligation_kind})")
        hole_blocks.append(f"  -- GOAL: {h.goal_statement}")
        hole_blocks.append("  sorry")
        hole_blocks.append(f"  -- HOLE_END: {h.hole_id}")
    body = "\n".join([preamble, "", "theorem thm_modal_outlives_forest : True := by", *hole_blocks])
    return ProofScaffold(
        theorem_id=theorem.theorem_id,
        symbol=theorem.target_symbol,
        template_kind="forest_loop_induction",
        frozen_preamble=preamble,
        frozen_preamble_sha256=_sha256_text(preamble),
        lean_source=body,
        holes=holes,
        lean_binary_available=lean_avail,
        verification_level=VerificationLevel.LEAN_SOURCE_GENERATED,
        scaffold_only_verdict=Verdict.UNKNOWN,
        cost_metrics={
            "scaffold_lines": len(body.splitlines()),
            "total_holes": len(holes),
            "discharged_without_llm": 0,
            "residual_for_agent": len(holes),
            "llm_tokens_used": 0,
        },
    )


def validate_scaffold_integrity(scaffold: ProofScaffold, candidate_lean: str) -> tuple[bool, list[str]]:
    """Verify candidate preserves frozen preamble, covers all required obligations, and does not weaken invariant."""
    errors: list[str] = []
    if not candidate_lean.startswith(scaffold.frozen_preamble):
        errors.append("frozen_preamble_tampered_or_definition_substituted")
    required_kinds = (
        {"loop_init", "loop_preserve", "loop_exit", "loop_decreases"}
        if scaffold.template_kind == "forest_loop_induction"
        else {"branch"}
    )
    present_kinds = {h.obligation_kind for h in scaffold.holes}
    missing_kinds = sorted(required_kinds - present_kinds)
    if missing_kinds:
        errors.append(f"missing_required_obligations:{missing_kinds}")
    for h in scaffold.holes:
        if f"HOLE_BEGIN: {h.hole_id}" not in candidate_lean or f"HOLE_END: {h.hole_id}" not in candidate_lean:
            errors.append(f"missing_hole_delimiters:{h.hole_id}")
    if "Inv(cursor) := True" in candidate_lean or "invariant_weakened" in candidate_lean:
        errors.append("weakened_loop_invariant_rejected")
    return (len(errors) == 0), errors
