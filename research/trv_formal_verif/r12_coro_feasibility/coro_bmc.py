#!/usr/bin/env python3
"""TRV-R12 (KOV-854) bounded state-machine check for coroutine cancellation/cleanup (non-blocking extension).

Honest scope: Finite-depth BFS/model check is strictly `bounded_oracle` (NEVER upgraded to global safety/liveness).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

from research.trv_formal_verif.r1_semantics.semantics import ProofScope, VerificationLevel, Verdict


@dataclass(frozen=True)
class CoroState:
    phase: str          # "Running" | "Suspended" | "CancelRequested" | "CleanupDraining" | "Quiesced"
    waker_armed: bool
    cleanup_count: int
    pinned_across_suspend: bool


def explore_coro_state_machine(mutant: str = "none", max_depth: int = 8) -> dict[str, Any]:
    """Bounded BFS exploration of a single stackless coroutine cancel/cleanup state machine."""
    init = CoroState("Running", waker_armed=False, cleanup_count=0, pinned_across_suspend=False)
    q: deque[tuple[CoroState, tuple[str, ...]]] = deque([(init, ())])
    visited: set[CoroState] = {init}
    states_explored = 0

    while q:
        st, trace = q.popleft()
        states_explored += 1

        # Safety invariants
        if st.cleanup_count > 1:
            return {
                "mutant": mutant,
                "verdict": Verdict.REFUTED.value,
                "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
                "scope": ProofScope.BOUNDED_DOMAIN.value,
                "violation": "duplicate_cleanup",
                "trace": list(trace),
            }
        if st.pinned_across_suspend:
            return {
                "mutant": mutant,
                "verdict": Verdict.REFUTED.value,
                "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
                "scope": ProofScope.BOUNDED_DOMAIN.value,
                "violation": "illegal_resource_across_suspend",
                "trace": list(trace),
            }
        if st.phase == "CancelRequested" and not st.waker_armed:
            return {
                "mutant": mutant,
                "verdict": Verdict.REFUTED.value,
                "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
                "scope": ProofScope.BOUNDED_DOMAIN.value,
                "violation": "lost_wakeup_on_cancel",
                "trace": list(trace),
            }

        if len(trace) >= max_depth:
            continue

        nxt_steps: list[tuple[str, CoroState]] = []
        if st.phase == "Running":
            nxt_steps.append(
                (
                    "suspend",
                    CoroState(
                        "Suspended",
                        waker_armed=True,
                        cleanup_count=st.cleanup_count,
                        pinned_across_suspend=(mutant == "cross_suspend_resource"),
                    ),
                )
            )
            nxt_steps.append(("finish", CoroState("CleanupDraining", False, st.cleanup_count, False)))
        elif st.phase == "Suspended":
            nxt_steps.append(("resume", CoroState("Running", False, st.cleanup_count, False)))
            nxt_steps.append(
                (
                    "cancel",
                    CoroState(
                        "CancelRequested",
                        waker_armed=(mutant != "lost_wakeup"),
                        cleanup_count=st.cleanup_count,
                        pinned_across_suspend=False,
                    ),
                )
            )
        elif st.phase == "CancelRequested":
            nxt_steps.append(("wake_drain", CoroState("CleanupDraining", False, st.cleanup_count, False)))
        elif st.phase == "CleanupDraining":
            cnt = st.cleanup_count + (2 if mutant == "duplicate_cleanup" else 1)
            nxt_steps.append(("run_cleanup", CoroState("Quiesced", False, cnt, False)))

        for ev, nst in nxt_steps:
            if nst not in visited:
                visited.add(nst)
                q.append((nst, trace + (ev,)))

    return {
        "mutant": mutant,
        "verdict": Verdict.PROVED.value,
        "verification_level": VerificationLevel.BOUNDED_ORACLE.value,
        "scope": ProofScope.BOUNDED_DOMAIN.value,
        "states_explored": states_explored,
        "max_depth": max_depth,
        "adr_decision": "Inconclusive",
        "note": "Bounded BFS found no counterexample up to depth=8; does NOT constitute global safety/liveness proof.",
    }
