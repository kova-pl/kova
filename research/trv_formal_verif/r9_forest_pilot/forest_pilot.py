#!/usr/bin/env python3
"""TRV-R9 (KOV-851) hir_modal_outlives forest induction, termination & constructor/mutator closed loop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import z3

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r2_corpus.independent_oracle import (
    oracle_is_valid_forest,
    oracle_modal_outlives,
)


def prove_push_island_preserves_valid_forest_z3() -> dict[str, Any]:
    """Z3 proof of constructor/mutator closed loop:
    If existing forest of size N satisfies `forall i < N, parent[i] < i` (topological acyclicity)
    and `push_island(p)` requires `-1 <= p < N`, then the extended forest of size N+1 preserves
    `parent[N] < N`, `depth[N] = 0 if p == -1 else depth[p] + 1`, and strict rank decrease `depth[parent[c]] < depth[c]`.
    """
    n = z3.Int("n")
    p = z3.Int("p")
    depth_p = z3.Int("depth_p")
    depth_new = z3.If(p == -1, z3.IntVal(0), depth_p + 1)

    s = z3.Solver()
    s.add(n >= 0)
    s.add(p >= -1, p < n)
    s.add(z3.Implies(p >= 0, depth_p >= 0))
    # Negation of postconditions: (1) p >= n (breaks topological order) OR (2) depth_new < 0 OR (3) p >= 0 and depth_p >= depth_new
    s.add(z3.Or(p >= n, depth_new < 0, z3.And(p >= 0, depth_p >= depth_new)))
    res = s.check()
    return {
        "property": "push_island_preserves_valid_forest_and_rank_decreases",
        "verdict": Verdict.PROVED.value if res == z3.unsat else Verdict.REFUTED.value,
        "verification_level": VerificationLevel.SMT_VERDICT.value,
        "remaining_assumption": "Assumes no arbitrary in-place parent[i] overwrite outside push_island.",
    }


def _model_outlives(parents: list[int], world: int, use_world: int, mutant: str = "none") -> bool:
    """Faithful model of stage1/hir_modal.keel:388-396 plus targeted in-contract mutants."""
    if mutant == "reversed_direction":
        cursor = world
        while cursor >= 0:
            if cursor == use_world:
                return True
            cursor = parents[cursor]
        return use_world < 0
    if mutant == "skip_current_node":
        cursor = parents[use_world] if use_world >= 0 else -1
        while cursor >= 0:
            if cursor == world:
                return True
            cursor = parents[cursor]
        return world < 0
    if mutant == "wrong_root_sentinel":
        cursor = use_world
        while cursor >= 0:
            if cursor == world:
                return True
            cursor = parents[cursor]
        return False  # bug: fails when world < 0
    # Faithful implementation of stage1/hir_modal.keel:388-396
    cursor = use_world
    while cursor >= 0:
        if cursor == world:
            return True
        cursor = parents[cursor]
    return world < 0


def enumerate_small_valid_forests(max_n: int = 4) -> list[list[int]]:
    """Generate valid topological forests of size 1..max_n for independent bounded cross-checking."""
    forests: list[list[int]] = []

    def gen(cur: list[int], target: int) -> None:
        idx = len(cur)
        if idx == target:
            forests.append(list(cur))
            return
        for p in range(-1, idx):
            cur.append(p)
            gen(cur, target)
            cur.pop()

    for size in range(1, max_n + 1):
        gen([], size)
    return forests


def check_outlives_against_oracle(mutant: str = "none", max_n: int = 4) -> dict[str, Any]:
    """Cross-check outlives model/mutant against independent oracle on all small valid forests."""
    forests = enumerate_small_valid_forests(max_n=max_n)
    for parents in forests:
        assert oracle_is_valid_forest(parents)
        n = len(parents)
        for w in range(-1, n):
            for uw in range(-1, n):
                got = _model_outlives(parents, w, uw, mutant=mutant)
                want = oracle_modal_outlives(parents, w, uw)
                if got != want:
                    return {
                        "mutant": mutant,
                        "verdict": Verdict.REFUTED.value,
                        "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
                        "counterexample": {"parents": parents, "world": w, "use_world": uw, "got": got, "want": want},
                        "requires_satisfied": True,
                    }
    return {
        "mutant": mutant,
        "verdict": Verdict.PROVED.value,
        "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
        "forests_checked": len(forests),
        "note": "Bounded cross-check over all topological forests up to N=4; universal induction requires Lean replay of R5 4-hole scaffold.",
    }


def run_forest_pilot() -> dict[str, Any]:
    ctor_proof = prove_push_island_preserves_valid_forest_z3()
    pos_check = check_outlives_against_oracle("none", max_n=4)
    neg_reversed = check_outlives_against_oracle("reversed_direction", max_n=4)
    neg_skip_cur = check_outlives_against_oracle("skip_current_node", max_n=4)
    neg_root = check_outlives_against_oracle("wrong_root_sentinel", max_n=4)
    cyclic_rejected = not oracle_is_valid_forest([1, 0])
    bad_parent_rejected = not oracle_is_valid_forest([5])
    return {
        "issue": "KOV-851",
        "source_mapping": "stage1/hir_modal.keel:388-396 (hir_modal_outlives)",
        "constructor_closed_loop": ctor_proof,
        "positive_bounded_cross_check": pos_check,
        "in_contract_mutants": {
            "reversed_direction": neg_reversed["verdict"],
            "skip_current_node": neg_skip_cur["verdict"],
            "wrong_root_sentinel": neg_root["verdict"],
        },
        "constructor_boundary_rejections": {
            "cyclic_forest_rejected": cyclic_rejected,
            "oob_parent_rejected": bad_parent_rejected,
        },
    }
