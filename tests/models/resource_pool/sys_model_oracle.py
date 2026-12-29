#!/usr/bin/env python3
"""Independent finite-state exhaustive enumerator reference oracle for the
KOV-1889 Resource-Pool System Model (RFC 0036 / RFC 0030 / RFC 0012).

Zero external dependencies: completely independent of Kova compiler, Z3, TLC,
and P. Serves as ground truth for small bounds (e.g. cap=2, workers=2;
cap=1, workers=2; cap=2, workers=3) across both safety invariants and temporal
liveness (`[](worker[i] == Waiting => <>worker[i] == Holding)`) under
explicit fairness assumptions (`no_fairness`, `weak_fairness`, `strong_fairness`).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import NamedTuple


VALID_VARIANTS = frozenset({
    "safe",
    "buggy_capacity_breach",
    "buggy_reentrant_over_alloc",
    "buggy_double_free",
    "buggy_leak",
    "buggy_starvation",
})

VALID_FAIRNESS = frozenset({
    "no_fairness",
    "weak_fairness",
    "strong_fairness",
})


class PoolState(NamedTuple):
    in_use: int
    faulted: int
    workers: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "in_use": self.in_use,
            "holding": sum(1 for w in self.workers if w == "Holding"),
            "faulted": self.faulted,
            "waiters": sum(1 for w in self.workers if w == "Waiting"),
            "workers": list(self.workers),
        }


@dataclass(frozen=True)
class TraceStep:
    action: str
    state: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {"action": self.action, "state": self.state}


@dataclass(frozen=True)
class OraclePropertyResult:
    model_id: str
    variant: str
    property_id: str
    property_kind: str  # "safety" | "liveness"
    verdict: str        # "PROVED" | "FAILED"
    status: str         # "proved" | "failed"
    bound: str
    fairness: str
    cap: int
    workers: int
    reachable_states: int
    explored_transitions: int
    detail: str
    counterexample_stem: tuple[TraceStep, ...] = ()
    counterexample_cycle: tuple[TraceStep, ...] = ()
    violated_invariant: str = ""
    provenance: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "variant": self.variant,
            "property_id": self.property_id,
            "property_kind": self.property_kind,
            "verdict": self.verdict,
            "status": self.status,
            "bound": self.bound,
            "fairness": self.fairness,
            "cap": self.cap,
            "workers": self.workers,
            "reachable_states": self.reachable_states,
            "explored_transitions": self.explored_transitions,
            "detail": self.detail,
            "violated_invariant": self.violated_invariant,
            "counterexample_stem": [s.to_dict() for s in self.counterexample_stem],
            "counterexample_cycle": [s.to_dict() for s in self.counterexample_cycle],
            "provenance": dict(self.provenance),
        }


def _replace_worker(workers: tuple[str, ...], idx: int, new_state: str) -> tuple[str, ...]:
    lst = list(workers)
    lst[idx] = new_state
    return tuple(lst)


def fair_action_names(num_workers: int) -> tuple[str, ...]:
    """System progress actions subject to fairness (`acquire`, `release`, `reclaim`).
    External arrivals (`request`) and faults (`fail`) are environment actions, not fair obligations."""
    actions: list[str] = []
    for w in range(num_workers):
        actions.append(f"acquire(w{w})")
        actions.append(f"release(w{w})")
        actions.append(f"reclaim(w{w})")
    return tuple(actions)


def enabled_transitions(
    state: PoolState,
    cap: int,
    variant: str,
) -> list[tuple[str, PoolState]]:
    """Return all deterministic `(action_label, next_state)` transitions enabled at `state`."""
    if variant not in VALID_VARIANTS:
        raise ValueError(f"Unknown model variant: {variant}")
    out: list[tuple[str, PoolState]] = []
    n = len(state.workers)

    for w in range(n):
        ws = state.workers[w]

        # 1. request(w): Idle -> Waiting
        if ws == "Idle":
            out.append((
                f"request(w{w})",
                PoolState(state.in_use, state.faulted, _replace_worker(state.workers, w, "Waiting")),
            ))

        # 2. acquire(w): Waiting -> Holding
        if ws == "Waiting":
            if variant == "buggy_capacity_breach":
                # Deliberate bug: missing strict `< cap` guard allows `in_use == cap -> cap + 1`
                # whenever `workers > cap` (demonstrates bound sensitivity: hidden at cap=2,workers=2,
                # exposed at cap=1,workers=2, cap=2,workers=3, and unbounded SMT!).
                if state.in_use <= cap:
                    out.append((
                        f"acquire(w{w})",
                        PoolState(state.in_use + 1, state.faulted, _replace_worker(state.workers, w, "Holding")),
                    ))
            elif variant == "buggy_starvation":
                # Deliberate lost-wakeup / inverted guard bug: non-zero worker requires `in_use > 0`
                # before acquiring, stranding worker 1 forever when worker 0 remains Idle.
                can_acq = state.in_use < cap if w == 0 else (0 < state.in_use < cap)
                if can_acq:
                    out.append((
                        f"acquire(w{w})",
                        PoolState(state.in_use + 1, state.faulted, _replace_worker(state.workers, w, "Holding")),
                    ))
            else:
                if state.in_use < cap:
                    out.append((
                        f"acquire(w{w})",
                        PoolState(state.in_use + 1, state.faulted, _replace_worker(state.workers, w, "Holding")),
                    ))
        elif variant == "buggy_reentrant_over_alloc" and ws == "Holding":
            # Deliberate bug: re-entrant acquire without capacity/ownership guard -> `in_use` exceeds `cap`
            # even when `workers == cap` (e.g. cap=2, workers=2 reaches in_use=3)!
            if state.in_use <= cap:
                out.append((
                    f"acquire_reentrant(w{w})",
                    PoolState(state.in_use + 1, state.faulted, state.workers),
                ))

        # 3. release(w): Holding -> Idle (or buggy double-free from Idle!)
        if ws == "Holding":
            if state.in_use > 0:
                out.append((
                    f"release(w{w})",
                    PoolState(state.in_use - 1, state.faulted, _replace_worker(state.workers, w, "Idle")),
                ))
        elif variant == "buggy_double_free" and ws == "Idle":
            # Deliberate bug: unguarded release from Idle decrements `in_use` (double-free / underflow).
            out.append((
                f"release(w{w})",
                PoolState(state.in_use - 1, state.faulted, state.workers),
            ))

        # 4. fail(w): Holding -> Faulted (resource still in_use until reclaimed)
        if ws == "Holding":
            out.append((
                f"fail(w{w})",
                PoolState(state.in_use, state.faulted + 1, _replace_worker(state.workers, w, "Faulted")),
            ))

        # 5. reclaim(w): Faulted -> Idle
        if ws == "Faulted" and state.faulted > 0:
            if variant == "buggy_leak":
                # Deliberate bug: clears `faulted` without decrementing `in_use` -> permanent resource leak!
                out.append((
                    f"reclaim(w{w})",
                    PoolState(state.in_use, state.faulted - 1, _replace_worker(state.workers, w, "Idle")),
                ))
            else:
                out.append((
                    f"reclaim(w{w})",
                    PoolState(state.in_use - 1, state.faulted - 1, _replace_worker(state.workers, w, "Idle")),
                ))

    return out


def check_state_invariants(state: PoolState, cap: int) -> str | None:
    """Return the first violated invariant name, or None if all safety invariants hold."""
    holding = sum(1 for w in state.workers if w == "Holding")
    actual_faulted = sum(1 for w in state.workers if w == "Faulted")
    if state.in_use < 0:
        return "capacity_underflow_double_free"
    if state.in_use > cap:
        return "capacity_overflow"
    if state.faulted < 0 or state.faulted > state.in_use:
        return "faulted_exceeds_in_use"
    if state.faulted != actual_faulted:
        return "faulted_accounting_mismatch"
    if state.in_use != holding + actual_faulted:
        return "resource_accounting_leak_or_double_free"
    return None


def _reconstruct_stem(
    parent: dict[PoolState, tuple[PoolState | None, str]],
    target: PoolState,
) -> tuple[TraceStep, ...]:
    rev: list[TraceStep] = []
    cur: PoolState | None = target
    while cur is not None:
        prev, act = parent[cur]
        rev.append(TraceStep(action=act, state=cur.to_dict()))
        cur = prev
    rev.reverse()
    return tuple(rev)


def explore_state_graph(
    cap: int,
    num_workers: int,
    variant: str,
    *,
    stop_expanding_unsafe: bool = True,
) -> tuple[
    PoolState,
    dict[PoolState, tuple[PoolState | None, str]],
    dict[PoolState, list[tuple[str, PoolState]]],
    tuple[PoolState, str] | None,
]:
    """Exhaustive BFS state-space enumeration for `(cap, num_workers, variant)`."""
    if cap < 1 or num_workers < 1:
        raise ValueError("cap and num_workers must be >= 1")
    init = PoolState(0, 0, tuple("Idle" for _ in range(num_workers)))
    parent: dict[PoolState, tuple[PoolState | None, str]] = {init: (None, "Init")}
    adj: dict[PoolState, list[tuple[str, PoolState]]] = {}
    queue: deque[PoolState] = deque([init])
    first_violation: tuple[PoolState, str] | None = None

    while queue:
        cur = queue.popleft()
        inv_err = check_state_invariants(cur, cap)
        if inv_err is not None:
            if first_violation is None:
                first_violation = (cur, inv_err)
            if stop_expanding_unsafe:
                adj[cur] = []
                continue
        edges = enabled_transitions(cur, cap, variant)
        # Keep state space bounded even if stop_expanding_unsafe=False on a leak/breach.
        filtered: list[tuple[str, PoolState]] = []
        for act, nxt in edges:
            if nxt.in_use < -1 or nxt.in_use > cap + 1:
                continue
            filtered.append((act, nxt))
            if nxt not in parent:
                parent[nxt] = (cur, act)
                queue.append(nxt)
        adj[cur] = filtered

    return init, parent, adj, first_violation


def _tarjan_sccs(
    nodes: set[PoolState],
    adj: dict[PoolState, list[tuple[str, PoolState]]],
) -> list[list[PoolState]]:
    """Iterative Tarjan's strongly connected components algorithm (no recursion limit issues)."""
    index_counter = 0
    indices: dict[PoolState, int] = {}
    lowlink: dict[PoolState, int] = {}
    stack: list[PoolState] = []
    on_stack: set[PoolState] = set()
    sccs: list[list[PoolState]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: list[tuple[PoolState, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, ei = call_stack[-1]
            nbrs = [nxt for _act, nxt in adj.get(v, ()) if nxt in nodes]
            if ei < len(nbrs):
                call_stack[-1] = (v, ei + 1)
                w = nbrs[ei]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    pv = call_stack[-1][0]
                    if lowlink[v] < lowlink[pv]:
                        lowlink[pv] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[PoolState] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
    return sccs


def _shortest_path_in_set(
    src: PoolState,
    dst: PoolState,
    allowed: set[PoolState],
    adj: dict[PoolState, list[tuple[str, PoolState]]],
) -> list[tuple[str, PoolState]]:
    if src == dst:
        return []
    prev: dict[PoolState, tuple[PoolState, str]] = {}
    q: deque[PoolState] = deque([src])
    seen: set[PoolState] = {src}
    while q:
        u = q.popleft()
        for act, v in adj.get(u, ()):
            if v not in allowed or v in seen:
                continue
            seen.add(v)
            prev[v] = (u, act)
            if v == dst:
                path: list[tuple[str, PoolState]] = []
                cur = dst
                while cur != src:
                    p, a = prev[cur]
                    path.append((a, cur))
                    cur = p
                path.reverse()
                return path
            q.append(v)
    raise RuntimeError("No path inside SCC")


def _build_scc_cycle(
    scc: list[PoolState],
    adj: dict[PoolState, list[tuple[str, PoolState]]],
) -> tuple[PoolState, tuple[TraceStep, ...]]:
    """Construct a concrete closed walk inside `scc` visiting all vertices & edges of `scc`."""
    scc_set = set(scc)
    ordered = sorted(scc)
    anchor = ordered[0]
    internal_edges: list[tuple[PoolState, str, PoolState]] = []
    for u in ordered:
        for act, v in adj.get(u, ()):
            if v in scc_set:
                internal_edges.append((u, act, v))

    cur = anchor
    steps: list[TraceStep] = []
    # Cover every internal edge at least once so every taken action and every state
    # disabling untaken fair actions is explicitly witnessed in the lasso trace.
    for u, act, v in internal_edges:
        if cur != u:
            for pa, pn in _shortest_path_in_set(cur, u, scc_set, adj):
                steps.append(TraceStep(action=pa, state=pn.to_dict()))
        steps.append(TraceStep(action=act, state=v.to_dict()))
        cur = v
    if cur != anchor:
        for pa, pn in _shortest_path_in_set(cur, anchor, scc_set, adj):
            steps.append(TraceStep(action=pa, state=pn.to_dict()))
    return anchor, tuple(steps)


def check_safety(
    cap: int = 2,
    workers: int = 2,
    variant: str = "safe",
    model_id: str = "resource_pool",
) -> OraclePropertyResult:
    """Exhaustively check all safety invariants for `(cap, workers, variant)`."""
    _, parent, adj, violation = explore_state_graph(cap, workers, variant, stop_expanding_unsafe=True)
    total_edges = sum(len(v) for v in adj.values())
    bound = f"cap={cap},workers={workers}"
    prov = {
        "backend": "finite_state_oracle",
        "bound": bound,
        "fairness": "none",
        "trace_origin": "live_independent_finite_state_oracle",
    }
    if violation is None:
        return OraclePropertyResult(
            model_id=model_id,
            variant=variant,
            property_id="safety_invariants",
            property_kind="safety",
            verdict="PROVED",
            status="proved",
            bound=bound,
            fairness="none",
            cap=cap,
            workers=workers,
            reachable_states=len(parent),
            explored_transitions=total_edges,
            detail=(
                f"Exhaustively verified all {len(parent)} reachable states and {total_edges} transitions "
                f"(0 <= in_use <= {cap}, exact accounting, no double-free, no leak)."
            ),
            provenance=prov,
        )

    bad_state, inv_name = violation
    stem = _reconstruct_stem(parent, bad_state)
    return OraclePropertyResult(
        model_id=model_id,
        variant=variant,
        property_id="safety_invariants",
        property_kind="safety",
        verdict="FAILED",
        status="failed",
        bound=bound,
        fairness="none",
        cap=cap,
        workers=workers,
        reachable_states=len(parent),
        explored_transitions=total_edges,
        detail=f"Safety invariant `{inv_name}` violated in {len(stem) - 1} transition(s) from Init.",
        violated_invariant=inv_name,
        counterexample_stem=stem,
        provenance=prov,
    )


def _find_fair_starvation_lasso(
    wait_nodes: set[PoolState],
    adj: dict[PoolState, list[tuple[str, PoolState]]],
    fair_actions: tuple[str, ...],
    fairness: str,
) -> tuple[PoolState, tuple[TraceStep, ...]] | None:
    """Find a concrete fair starvation lasso inside `wait_nodes`, or None if liveness holds."""
    if not wait_nodes:
        return None

    # Precompute enabled fair actions per state in full reachable graph.
    enabled_fair_at: dict[PoolState, set[str]] = {}
    fair_set = set(fair_actions)
    for s in wait_nodes:
        enabled_fair_at[s] = {act for act, _ in adj.get(s, ()) if act in fair_set}

    # 1. Under no_fairness, any waiting state can stutter forever (`s -> stutter -> s`).
    if fairness == "no_fairness":
        anchor = sorted(wait_nodes)[0]
        return anchor, (TraceStep(action="stutter", state=anchor.to_dict()),)

    # 2. Check stuttering singletons `{s}`: a stuttering cycle at `s` satisfies WF and SF
    #    iff NO fair action is enabled at `s` (e.g. lost wakeup / leaked-out capacity deadlock).
    for s in sorted(wait_nodes):
        if not enabled_fair_at[s]:
            return s, (TraceStep(action="stutter(deadlock_or_lost_wakeup)", state=s.to_dict()),)

    # 3. Check non-trivial SCCs inside `wait_nodes`.
    if fairness == "weak_fairness":
        for scc in _tarjan_sccs(wait_nodes, adj):
            scc_set = set(scc)
            has_internal_edge = any(
                nxt in scc_set for u in scc for _a, nxt in adj.get(u, ())
            )
            if not has_internal_edge:
                continue
            taken_actions = {
                act
                for u in scc
                for act, nxt in adj.get(u, ())
                if nxt in scc_set and act in fair_set
            }
            # A fair action violates WF on `scc` iff it is enabled at EVERY state of `scc`
            # and never taken inside `scc`.
            wf_violated = False
            for a in fair_actions:
                if a in taken_actions:
                    continue
                if all(a in enabled_fair_at[u] for u in scc):
                    wf_violated = True
                    break
            if not wf_violated:
                return _build_scc_cycle(scc, adj)
        return None

    if fairness == "strong_fairness":
        # Iterative pruning: inside any candidate SCC, if a fair action `a` is enabled at
        # SOME state in the SCC and never taken inside the SCC, no strongly-fair cycle can
        # contain any state where `a` is enabled -> prune those states and repeat.
        worklist: deque[set[PoolState]] = deque([set(wait_nodes)])
        while worklist:
            sub = worklist.popleft()
            for scc in _tarjan_sccs(sub, adj):
                scc_set = set(scc)
                has_internal_edge = any(
                    nxt in scc_set for u in scc for _a, nxt in adj.get(u, ())
                )
                if not has_internal_edge:
                    continue
                taken_actions = {
                    act
                    for u in scc
                    for act, nxt in adj.get(u, ())
                    if nxt in scc_set and act in fair_set
                }
                offending: set[PoolState] = set()
                for a in fair_actions:
                    if a in taken_actions:
                        continue
                    for u in scc:
                        if a in enabled_fair_at[u]:
                            offending.add(u)
                if not offending:
                    return _build_scc_cycle(scc, adj)
                remaining = scc_set - offending
                if remaining:
                    worklist.append(remaining)
        return None

    raise ValueError(f"Unknown fairness mode: {fairness}")


def check_liveness(
    cap: int = 2,
    workers: int = 2,
    variant: str = "safe",
    fairness: str = "weak_fairness",
    model_id: str = "resource_pool",
) -> OraclePropertyResult:
    """Exhaustively check `eventual_service` (`[](Waiting => <>Holding)`) under `fairness`."""
    if fairness not in VALID_FAIRNESS:
        raise ValueError(f"Unknown fairness mode: {fairness}")
    _, parent, adj, _ = explore_state_graph(
        cap, workers, variant, stop_expanding_unsafe=False
    )
    total_edges = sum(len(v) for v in adj.values())
    bound = f"cap={cap},workers={workers}"
    fair_acts = fair_action_names(workers)
    prov = {
        "backend": "finite_state_oracle",
        "bound": bound,
        "fairness": fairness,
        "trace_origin": "live_independent_finite_state_oracle",
    }

    for w in range(workers):
        wait_nodes = {s for s in parent if s.workers[w] == "Waiting"}
        lasso = _find_fair_starvation_lasso(wait_nodes, adj, fair_acts, fairness)
        if lasso is not None:
            anchor, cycle = lasso
            stem = _reconstruct_stem(parent, anchor)
            return OraclePropertyResult(
                model_id=model_id,
                variant=variant,
                property_id="eventual_service",
                property_kind="liveness",
                verdict="FAILED",
                status="failed",
                bound=bound,
                fairness=fairness,
                cap=cap,
                workers=workers,
                reachable_states=len(parent),
                explored_transitions=total_edges,
                detail=(
                    f"Liveness `eventual_service` violated for worker w{w} under `{fairness}` "
                    f"(stem={len(stem) - 1} step(s), cycle={len(cycle)} step(s))."
                ),
                violated_invariant=f"eventual_service(w{w})",
                counterexample_stem=stem,
                counterexample_cycle=cycle,
                provenance=prov,
            )

    return OraclePropertyResult(
        model_id=model_id,
        variant=variant,
        property_id="eventual_service",
        property_kind="liveness",
        verdict="PROVED",
        status="proved",
        bound=bound,
        fairness=fairness,
        cap=cap,
        workers=workers,
        reachable_states=len(parent),
        explored_transitions=total_edges,
        detail=(
            f"Exhaustively verified `eventual_service` for all {workers} worker(s) across "
            f"{len(parent)} reachable states under `{fairness}` (bound {bound})."
        ),
        provenance=prov,
    )
