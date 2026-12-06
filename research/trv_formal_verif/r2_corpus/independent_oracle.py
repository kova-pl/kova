#!/usr/bin/env python3
"""Independent mathematical specifications and reference oracles (TRV-R2 / KOV-844).

Strict rule: Never calls the compiler implementation under test as its own oracle.
Finite-domain enumeration is cross-checking, not a universal loop/tree theorem.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Canonical tag constants verified from stage1/hir.keel:41-45
HIR_REF_NONE = 0
HIR_REF_MUT = 1
HIR_REF_FROZEN = 2
HIR_REF_ANY = 3
HIR_REF_TEMP_RO = 4
VALID_REF_TAGS = (HIR_REF_NONE, HIR_REF_MUT, HIR_REF_FROZEN, HIR_REF_ANY, HIR_REF_TEMP_RO)

# Canonical exit/stmt constants verified from stage1/hir_cfg.keel:15-18 & stage1/hir.keel:163-169
HIR_EXIT_NORMAL = 0
HIR_EXIT_ERROR = 1
HIR_EXIT_TRAP = 2
HIR_EXIT_CANCEL = 3

HIR_STMT_USING = 2
HIR_STMT_DEFER = 7
HIR_STMT_ERRDEFER = 8


# Independent explicit allowed relation table for hir_ref_subtype (exact biconditional)
_ALLOWED_REF_SUBTYPE_PAIRS: frozenset[tuple[int, int]] = frozenset({
    (HIR_REF_NONE, HIR_REF_NONE),
    (HIR_REF_MUT, HIR_REF_MUT),
    (HIR_REF_FROZEN, HIR_REF_FROZEN),
    (HIR_REF_ANY, HIR_REF_ANY),
    (HIR_REF_TEMP_RO, HIR_REF_TEMP_RO),
    # Downgrading managed references to universal read-only ANY
    (HIR_REF_MUT, HIR_REF_ANY),
    (HIR_REF_FROZEN, HIR_REF_ANY),
    (HIR_REF_TEMP_RO, HIR_REF_ANY),
})


def oracle_ref_subtype(actual: int, expected: int) -> bool:
    """Independent specification of AllowedRefSubtype(actual, expected)."""
    if actual not in VALID_REF_TAGS or expected not in VALID_REF_TAGS:
        raise ValueError(f"out of domain: ({actual}, {expected})")
    return (actual, expected) in _ALLOWED_REF_SUBTYPE_PAIRS


def oracle_adapt_ref(receiver: int, field: int) -> int:
    """Independent specification of SpecAdaptRef(receiver, field)."""
    if receiver not in VALID_REF_TAGS or field not in VALID_REF_TAGS:
        raise ValueError(f"out of domain: ({receiver}, {field})")
    if field == HIR_REF_NONE:
        return HIR_REF_NONE
    if receiver == HIR_REF_TEMP_RO:
        return HIR_REF_TEMP_RO
    if receiver == HIR_REF_ANY:
        return HIR_REF_ANY
    if receiver == HIR_REF_FROZEN and field == HIR_REF_MUT:
        return HIR_REF_FROZEN
    return field


def oracle_is_valid_forest(parents: list[int]) -> bool:
    """Check ValidForest: every parent is -1 or in 0..N-1, and the parent relation is acyclic."""
    n = len(parents)
    for i, p in enumerate(parents):
        if p != -1 and not (0 <= p < n):
            return False
        seen = {i}
        cur = p
        while cur != -1:
            if cur in seen:
                return False
            seen.add(cur)
            if not (0 <= cur < n):
                return False
            cur = parents[cur]
    return True


def oracle_modal_outlives(parents: list[int], world: int, use_world: int) -> bool:
    """Independent ancestor specification for hir_modal_outlives on a ValidForest.

    Requires: oracle_is_valid_forest(parents) and world in {-1} U 0..N-1 and use_world in {-1} U 0..N-1.
    """
    n = len(parents)
    if not oracle_is_valid_forest(parents):
        raise ValueError("precondition_violation: InvalidForest (belongs to caller/constructor boundary)")
    if not (-1 <= world < n and -1 <= use_world < n):
        raise ValueError("precondition_violation: island slot out of bounds")
    if world < 0:
        return True
    cur = use_world
    while cur >= 0:
        if cur == world:
            return True
        cur = parents[cur]
    return False


@dataclass(frozen=True)
class CleanupAction:
    action_id: int
    parent: int
    kind: int  # HIR_STMT_DEFER, HIR_STMT_ERRDEFER, HIR_STMT_USING, or other lexical end
    label: str


def oracle_is_valid_cleanup_chain(cleanups: list[CleanupAction], start: int, floor: int) -> bool:
    """Check acyclic persistent cleanup chain reaching floor."""
    n = len(cleanups)
    seen: set[int] = set()
    cur = start
    while cur != floor:
        if cur < 0 or cur >= n or cur in seen:
            return False
        seen.add(cur)
        cur = cleanups[cur].parent
    return True


def oracle_cfg_unwind_plan(
    cleanups: list[CleanupAction], start: int, floor: int, reason: int
) -> list[tuple[str, str]]:
    """Independent reference specification for hir_cfg_unwind cleanup actions in LIFO order."""
    if not oracle_is_valid_cleanup_chain(cleanups, start, floor):
        raise ValueError("precondition_violation: invalid cleanup chain")
    if reason not in (HIR_EXIT_NORMAL, HIR_EXIT_ERROR, HIR_EXIT_TRAP, HIR_EXIT_CANCEL):
        raise ValueError("precondition_violation: invalid exit reason")
    trace: list[tuple[str, str]] = []
    cur = start
    while cur != floor:
        act = cleanups[cur]
        cur = act.parent
        if act.kind == HIR_STMT_ERRDEFER and reason == HIR_EXIT_NORMAL:
            continue
        if act.kind in (HIR_STMT_DEFER, HIR_STMT_ERRDEFER):
            trace.append(("CLEANUP", act.label))
        elif act.kind == HIR_STMT_USING:
            trace.append(("CLEANUP", act.label))
            trace.append(("END", act.label))
        else:
            trace.append(("END", act.label))
    return trace


def verify_counterexample_in_contract(
    case_requires: dict[str, Any],
    candidate_input: dict[str, Any],
    verdict: str,
) -> tuple[bool, str]:
    """Validate that a reported counterexample satisfies all requires and verdict is strictly refuted."""
    if verdict != "refuted":
        return False, f"verdict_not_refuted:{verdict}"
    kind = case_requires.get("kind")
    if kind == "ref_pair":
        a, b = candidate_input.get("actual"), candidate_input.get("expected")
        if a in VALID_REF_TAGS and b in VALID_REF_TAGS:
            return True, "ok"
        return False, "counterexample_violates_ref_pair_requires"
    if kind == "valid_forest":
        parents = candidate_input.get("parents", [])
        w = candidate_input.get("world")
        uw = candidate_input.get("use_world")
        if (
            isinstance(parents, list)
            and oracle_is_valid_forest(parents)
            and isinstance(w, int)
            and isinstance(uw, int)
            and -1 <= w < len(parents)
            and -1 <= uw < len(parents)
        ):
            return True, "ok"
        return False, "counterexample_violates_valid_forest_requires"
    return False, f"unknown_requires_kind:{kind}"
