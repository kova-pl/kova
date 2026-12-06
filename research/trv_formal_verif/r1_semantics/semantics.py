#!/usr/bin/env python3
"""TRV-R1 (KOV-843) minimal operational semantics, frozen theorems, and trust boundary."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class OverflowMode(str, Enum):
    CHECKED_ERROR = "checked_error"
    CHECKED_TRAP = "checked_trap"
    WRAPPING = "wrapping"
    SATURATING = "saturating"


class ExitKind(str, Enum):
    RETURN = "return"
    ERROR = "error"
    TRAP = "trap"
    CANCEL = "cancel"
    DIVERGE = "diverge"


class Verdict(str, Enum):
    PROVED = "proved"
    REFUTED = "refuted"
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"
    TIMEOUT = "timeout"
    ERROR = "error"
    INFEASIBLE = "infeasible"


class VerificationLevel(str, Enum):
    KERNEL_CHECKED = "kernel_checked"
    CHECKABLE_CERTIFICATE = "checkable_certificate"
    SMT_VERDICT = "smt_verdict"
    BOUNDED_ORACLE = "bounded_oracle"
    LEAN_SOURCE_GENERATED = "lean_source_generated"
    UNSUPPORTED = "unsupported"


class ProofScope(str, Enum):
    PROGRAM_UNIVERSAL = "program_universal"
    BOUNDED_DOMAIN = "bounded_domain"
    MODEL_INTERNAL = "model_internal"


class GuaranteeKind(str, Enum):
    PARTIAL = "partial"
    TOTAL = "total"
    SAFETY = "safety"


class SpecStrength(str, Enum):
    EXACT_BICONDITIONAL = "exact_biconditional"
    CONSERVATIVE_SAFETY = "conservative_safety"


@dataclass(frozen=True)
class MachineIntType:
    bits: int
    signed: bool
    overflow: OverflowMode

    @property
    def min_val(self) -> int:
        return -(1 << (self.bits - 1)) if self.signed else 0

    @property
    def max_val(self) -> int:
        return (1 << (self.bits - 1)) - 1 if self.signed else (1 << self.bits) - 1

    def in_range(self, v: int) -> bool:
        return self.min_val <= v <= self.max_val


I64_CHECKED_TRAP = MachineIntType(bits=64, signed=True, overflow=OverflowMode.CHECKED_TRAP)
I64_WRAPPING = MachineIntType(bits=64, signed=True, overflow=OverflowMode.WRAPPING)
U64_CHECKED_ERROR = MachineIntType(bits=64, signed=False, overflow=OverflowMode.CHECKED_ERROR)


@dataclass(frozen=True)
class EvalOutcome:
    exit_kind: ExitKind
    value: Any = None
    cleanup_trace: tuple[str, ...] = ()
    note: str = ""


def eval_machine_add(ty: MachineIntType, a: int, b: int) -> EvalOutcome:
    """Operational semantics for machine integer addition distinct from MathInt."""
    if not (ty.in_range(a) and ty.in_range(b)):
        return EvalOutcome(ExitKind.TRAP, None, note="input_out_of_machine_domain")
    raw = a + b
    if ty.in_range(raw):
        return EvalOutcome(ExitKind.RETURN, raw)
    if ty.overflow == OverflowMode.CHECKED_TRAP:
        return EvalOutcome(ExitKind.TRAP, None, note="signed_or_unsigned_overflow_trap")
    if ty.overflow == OverflowMode.CHECKED_ERROR:
        return EvalOutcome(ExitKind.ERROR, "OverflowError", note="checked_overflow_error")
    if ty.overflow == OverflowMode.WRAPPING:
        mod = 1 << ty.bits
        wrapped = raw % mod
        if ty.signed and wrapped >= (1 << (ty.bits - 1)):
            wrapped -= mod
        return EvalOutcome(ExitKind.RETURN, wrapped, note="wrapping_modulo_2_n")
    # SATURATING
    clamped = ty.max_val if raw > ty.max_val else ty.min_val
    return EvalOutcome(ExitKind.RETURN, clamped, note="saturating_clamp")


def eval_short_circuit_and(lhs_fn: Callable[[], EvalOutcome], rhs_fn: Callable[[], EvalOutcome]) -> EvalOutcome:
    """Short-circuit &&: if lhs returns False, rhs is NOT evaluated (effects/traps suppressed)."""
    lhs = lhs_fn()
    if lhs.exit_kind != ExitKind.RETURN:
        return lhs
    if lhs.value is False:
        return EvalOutcome(ExitKind.RETURN, False, cleanup_trace=lhs.cleanup_trace)
    rhs = rhs_fn()
    return EvalOutcome(
        rhs.exit_kind,
        bool(rhs.value) if rhs.exit_kind == ExitKind.RETURN else rhs.value,
        cleanup_trace=lhs.cleanup_trace + rhs.cleanup_trace,
        note=rhs.note,
    )


@dataclass(frozen=True)
class PreconditionResponsibility:
    name: str
    enforced_by: str  # "caller", "constructor", "mutator"
    description: str


@dataclass(frozen=True)
class TrustedComponent:
    name: str
    layer: str  # "source_to_model", "model_checker", "solver", "codegen_preservation"
    in_tcb: bool
    mitigation: str


@dataclass(frozen=True)
class FrozenTheorem:
    theorem_id: str
    target_symbol: str
    source_file: str
    semantic_profile: str
    spec_strength: SpecStrength
    guarantee: GuaranteeKind
    scope: ProofScope
    statement: str
    transitive_defs: dict[str, str]
    preconditions: list[PreconditionResponsibility]
    allowed_axioms: tuple[str, ...]
    writable_proof_holes: tuple[str, ...]
    expected_exits: tuple[ExitKind, ...]
    tcb_inventory: list[TrustedComponent] = field(default_factory=list)

    def canonical_digest(self) -> str:
        payload = {
            "theorem_id": self.theorem_id,
            "target_symbol": self.target_symbol,
            "source_file": self.source_file,
            "semantic_profile": self.semantic_profile,
            "spec_strength": self.spec_strength.value,
            "guarantee": self.guarantee.value,
            "scope": self.scope.value,
            "statement": self.statement,
            "transitive_defs": dict(sorted(self.transitive_defs.items())),
            "allowed_axioms": list(self.allowed_axioms),
            "expected_exits": [e.value for e in self.expected_exits],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


def check_domain_feasibility(domain_samples: list[dict[str, Any]], requires_pred: Callable[[dict[str, Any]], bool]) -> Verdict:
    """Distinguish empty input domain (INFEASIBLE) from non-empty feasible domain."""
    feasible = [s for s in domain_samples if requires_pred(s)]
    if not feasible:
        return Verdict.INFEASIBLE
    return Verdict.PROVED


def check_spec_weakening(
    frozen: FrozenTheorem,
    candidate_strength: SpecStrength,
    candidate_statement: str,
) -> tuple[bool, str]:
    """Reject specification weakening (e.g. biconditional -> one-way safety) or statement drift."""
    if frozen.spec_strength == SpecStrength.EXACT_BICONDITIONAL and candidate_strength != SpecStrength.EXACT_BICONDITIONAL:
        return False, "spec_weakened_from_exact_biconditional_to_conservative"
    if candidate_statement.strip() != frozen.statement.strip():
        return False, "frozen_theorem_statement_modified"
    return True, "ok"


def check_exit_coverage(frozen: FrozenTheorem, modeled_exits: set[ExitKind]) -> tuple[bool, list[str]]:
    """Verify every required exit kind in the frozen theorem is modeled (no silent exit drop)."""
    missing = [e.value for e in frozen.expected_exits if e not in modeled_exits]
    return (len(missing) == 0), missing


def build_frozen_theorems() -> list[FrozenTheorem]:
    base_tcb = [
        TrustedComponent("keel_extractor_poc", "source_to_model", True, "Differential testing vs independent oracle + R16 rules"),
        TrustedComponent("z3_5_4_1", "solver", True, "Recorded strictly as smt_verdict, not kernel_checked"),
        TrustedComponent("stage1_llvm_codegen", "codegen_preservation", True, "Tracked separately; model theorem != codegen soundness"),
    ]
    return [
        FrozenTheorem(
            theorem_id="THM-REF-SUBTYPE-EXACT",
            target_symbol="hir_ref_subtype",
            source_file="stage1/hir_modal.keel",
            semantic_profile="trv.scalar_enum.v1",
            spec_strength=SpecStrength.EXACT_BICONDITIONAL,
            guarantee=GuaranteeKind.TOTAL,
            scope=ProofScope.PROGRAM_UNIVERSAL,
            statement="forall actual expected in {0..4}, hir_ref_subtype(actual, expected) <-> AllowedRefSubtype(actual, expected)",
            transitive_defs={
                "HIR_REF_DOMAIN": "{NONE=0, MUT=1, FROZEN=2, ANY=3, TEMP_RO=4}",
                "AllowedRefSubtype": "(a == e) \\/ (e == ANY /\\ a in {MUT, FROZEN, TEMP_RO})",
            },
            preconditions=[
                PreconditionResponsibility("valid_ref_kind", "caller", "actual and expected are valid HIR_REF_* tags in 0..4"),
            ],
            allowed_axioms=("propext", "Classical.choice", "Quot.sound"),
            writable_proof_holes=("hole_ref_subtype_main",),
            expected_exits=(ExitKind.RETURN,),
            tcb_inventory=base_tcb,
        ),
        FrozenTheorem(
            theorem_id="THM-ADAPT-REF-EXACT",
            target_symbol="hir_adapt_ref",
            source_file="stage1/hir_modal.keel",
            semantic_profile="trv.scalar_enum.v1",
            spec_strength=SpecStrength.EXACT_BICONDITIONAL,
            guarantee=GuaranteeKind.TOTAL,
            scope=ProofScope.PROGRAM_UNIVERSAL,
            statement="forall receiver field in {0..4}, hir_adapt_ref(receiver, field) == SpecAdaptRef(receiver, field)",
            transitive_defs={
                "HIR_REF_DOMAIN": "{NONE=0, MUT=1, FROZEN=2, ANY=3, TEMP_RO=4}",
                "SpecAdaptRef": (
                    "if field == NONE then NONE "
                    "else if receiver == TEMP_RO then TEMP_RO "
                    "else if receiver == ANY then ANY "
                    "else if receiver == FROZEN /\\ field == MUT then FROZEN "
                    "else field"
                ),
            },
            preconditions=[
                PreconditionResponsibility("valid_ref_kind", "caller", "receiver and field are valid HIR_REF_* tags in 0..4"),
            ],
            allowed_axioms=("propext", "Classical.choice", "Quot.sound"),
            writable_proof_holes=("hole_adapt_ref_main",),
            expected_exits=(ExitKind.RETURN,),
            tcb_inventory=base_tcb,
        ),
        FrozenTheorem(
            theorem_id="THM-MODAL-OUTLIVES-FOREST",
            target_symbol="hir_modal_outlives",
            source_file="stage1/hir_modal.keel",
            semantic_profile="trv.region_forest.v1",
            spec_strength=SpecStrength.EXACT_BICONDITIONAL,
            guarantee=GuaranteeKind.TOTAL,
            scope=ProofScope.PROGRAM_UNIVERSAL,
            statement="ValidForest(hir.islands) -> hir_modal_outlives(hir, world, use_world) <-> (world < 0 \\/ Ancestor(hir.islands, world, use_world))",
            transitive_defs={
                "ValidForest": "forall i in 0..N-1, parent[i] in {-1} U {0..N-1} /\\ acyclic(parent)",
                "Ancestor": "reflexive-transitive closure of parent from use_world to world",
            },
            preconditions=[
                PreconditionResponsibility("valid_forest", "constructor", "Island creation initializes parent=-1 or existing valid island < new_id"),
                PreconditionResponsibility("valid_forest_preserved", "mutator", "No mutation introduces cycles or out-of-bounds parent indices"),
                PreconditionResponsibility("valid_island_ids", "caller", "world.slot and use_world.slot are -1 or in 0..len(islands)-1"),
            ],
            allowed_axioms=("propext", "Classical.choice", "Quot.sound"),
            writable_proof_holes=("hole_outlives_init", "hole_outlives_preserve", "hole_outlives_exit", "hole_outlives_decreases"),
            expected_exits=(ExitKind.RETURN,),
            tcb_inventory=base_tcb,
        ),
        FrozenTheorem(
            theorem_id="THM-CFG-UNWIND-TRACE",
            target_symbol="hir_cfg_unwind",
            source_file="stage1/hir_cfg.keel",
            semantic_profile="trv.cleanup_trace.v1",
            spec_strength=SpecStrength.EXACT_BICONDITIONAL,
            guarantee=GuaranteeKind.PARTIAL,
            scope=ProofScope.PROGRAM_UNIVERSAL,
            statement="ValidCleanupChain(b.cleanups, ctx.cleanup, floor) -> CleanupTrace(hir_cfg_unwind) == ExpectedUnwindPlan(ctx.cleanup, floor, reason)",
            transitive_defs={
                "ValidCleanupChain": "acyclic persistent stack from ctx.cleanup reaching floor",
                "ExpectedUnwindPlan": "LIFO actions from ctx.cleanup to floor excluding ERRDEFER when reason == HIR_EXIT_NORMAL",
            },
            preconditions=[
                PreconditionResponsibility("acyclic_cleanup_stack", "constructor", "Each pushed cleanup points strictly to an earlier index or floor"),
                PreconditionResponsibility("well_typed_exit_reason", "caller", "reason in {NORMAL=0, ERROR=1, TRAP=2, CANCEL=3}"),
            ],
            allowed_axioms=("propext", "Classical.choice", "Quot.sound"),
            writable_proof_holes=("hole_unwind_lifo", "hole_unwind_errdefer_filter"),
            expected_exits=(ExitKind.RETURN, ExitKind.ERROR, ExitKind.TRAP),
            tcb_inventory=base_tcb,
        ),
    ]


def export_frozen_theorems(out_path: Path) -> dict[str, Any]:
    theorems = build_frozen_theorems()
    data = {
        "schema_version": "trv.frozen_theorems.v1",
        "issue": "KOV-843",
        "theorems": [
            {
                **asdict(t),
                "spec_strength": t.spec_strength.value,
                "guarantee": t.guarantee.value,
                "scope": t.scope.value,
                "expected_exits": [e.value for e in t.expected_exits],
                "canonical_digest": t.canonical_digest(),
            }
            for t in theorems
        ],
    }
    out_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


if __name__ == "__main__":
    out = Path(__file__).resolve().parent / "frozen_theorems.json"
    export_frozen_theorems(out)
    print(f"Wrote {out}")
