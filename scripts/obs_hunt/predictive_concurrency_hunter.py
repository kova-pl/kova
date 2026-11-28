#!/usr/bin/env python3
"""
Keel RFC-0012 Pillar 3: Predictive Concurrency & Async TOCTOU Hunter (Z3).

Directly consumes normal, non-failing runtime event traces matching
`include/keel/runtime/rt_obs_stub.h` (`keel_obs_event_rec_t`) and encodes
Maximal-Causality / Happens-Before constraints in Z3 to predict:
  1. Latent Lock-Order Inversion Deadlocks (even when observed lock contention == 0)
  2. Latent Async Suspension TOCTOU / Lost-Update Atomicity Violations across
     uncolored fiber I/O suspension points (`KEEL_OBS_TASK_SUSPEND` .. `RESUME`)
"""

from __future__ import annotations
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, List, Optional, Tuple
import z3


class KeelObsEventKind(IntEnum):
    """Exact numbering from include/keel/runtime/rt_obs_stub.h (keel_obs_site_id_t)."""
    TASK_SPAWN = 10
    TASK_PARK = 11
    TASK_YIELD = 12
    TASK_SUSPEND = 13
    TASK_RESUME = 14
    TASK_COMPLETE = 16
    LOCK_CONTENDED = 21
    LOCK_ACQUIRE = 22
    LOCK_RELEASE = 23
    IO_SUBMIT = 24
    IO_COMPLETE = 27
    # Ephemeral probe scalar state events (--probe / Flight Recorder)
    PROBE_STATE_READ = 101
    PROBE_STATE_WRITE = 102


@dataclass(frozen=True)
class KeelObsEventRec:
    """Mirrors C `keel_obs_event_rec_t` in include/keel/runtime/rt_obs_stub.h."""
    seq_idx: int
    mono_ns: int
    entity_id: int       # Fiber / task ID
    generation: int      # Fiber generation
    site_id: int         # Normalized HIR callsite ID
    worker_id: int
    event_kind: KeelObsEventKind
    target_id: int       # fields[0]: lock_id, child_task_id, or SlotMap key/handle
    target_gen: int = 1  # fields[1]: SlotMap generation or lock epoch
    scalar_val: int = 0  # fields[2]: observed scalar value (e.g., balance_cents)


@dataclass(frozen=True)
class PredictedDeadlock:
    fiber_a: int
    fiber_b: int
    lock_held_by_a: int
    lock_wanted_by_a: int
    site_a_wait: int
    lock_held_by_b: int
    lock_wanted_by_b: int
    site_b_wait: int
    witness_schedule: List[Tuple[int, int, str, int, int]]  # (order, fiber, kind, target, site_id)


@dataclass(frozen=True)
class PredictedAsyncToctou:
    victim_fiber: int
    interfering_fiber: int
    resource_key: Tuple[int, int]  # (target_id, target_gen)
    read_site_id: int
    suspend_site_id: int
    write_site_id: int
    interfering_write_site_id: int
    witness_schedule: List[Tuple[int, int, str, int, int]]


def _extract_lock_intervals(
    events: List[KeelObsEventRec],
) -> Dict[int, List[Tuple[int, Optional[int]]]]:
    """Pairs LOCK_ACQUIRE -> matching LOCK_RELEASE indices per lock_id."""
    stacks: Dict[Tuple[int, int], List[int]] = {}
    intervals: Dict[int, List[Tuple[int, Optional[int]]]] = {}
    for ev in events:
        key = (ev.entity_id, ev.target_id)
        if ev.event_kind == KeelObsEventKind.LOCK_ACQUIRE:
            stacks.setdefault(key, []).append(ev.seq_idx)
        elif ev.event_kind == KeelObsEventKind.LOCK_RELEASE:
            acq_idx = stacks[key].pop()
            intervals.setdefault(ev.target_id, []).append((acq_idx, ev.seq_idx))
    for (_, lock_id), rem in stacks.items():
        for acq_idx in rem:
            intervals.setdefault(lock_id, []).append((acq_idx, None))
    return intervals


def predict_lock_deadlocks_z3(events: List[KeelObsEventRec]) -> List[PredictedDeadlock]:
    """
    Given a single normal, non-deadlocking trace, encodes feasible schedule prefixes
    in Z3 to check whether two fibers can simultaneously reach waiting states on
    locks held by each other while respecting per-fiber program order, task spawn
    causality, and mutual exclusion of all preceding lock acquisitions.
    """
    by_fiber: Dict[int, List[KeelObsEventRec]] = {}
    spawn_edges: List[Tuple[int, int]] = []  # (parent_spawn_seq, child_first_seq)
    first_event_of_fiber: Dict[int, int] = {}

    for ev in events:
        by_fiber.setdefault(ev.entity_id, []).append(ev)
        if ev.entity_id not in first_event_of_fiber:
            first_event_of_fiber[ev.entity_id] = ev.seq_idx
    for ev in events:
        if ev.event_kind == KeelObsEventKind.TASK_SPAWN and ev.target_id in first_event_of_fiber:
            spawn_edges.append((ev.seq_idx, first_event_of_fiber[ev.target_id]))

    intervals = _extract_lock_intervals(events)

    # Enumerate candidate nested lock acquisition events: fiber holds L1 while acquiring L2
    nested_waits: List[Tuple[int, int, int, int]] = []  # (fiber, wait_acq_idx, held_lock, wanted_lock)
    for fiber_id, fevs in by_fiber.items():
        held: Dict[int, int] = {}  # lock_id -> acq_seq_idx
        for ev in fevs:
            if ev.event_kind == KeelObsEventKind.LOCK_ACQUIRE:
                for held_lock, _ in held.items():
                    if held_lock != ev.target_id:
                        nested_waits.append((fiber_id, ev.seq_idx, held_lock, ev.target_id))
                held[ev.target_id] = ev.seq_idx
            elif ev.event_kind == KeelObsEventKind.LOCK_RELEASE:
                held.pop(ev.target_id, None)

    results: List[PredictedDeadlock] = []
    seen_pairs = set()

    for i, (fa, wait_a, held_a, want_a) in enumerate(nested_waits):
        for fb, wait_b, held_b, want_b in nested_waits[i + 1:]:
            if fa == fb or not (want_a == held_b and want_b == held_a):
                continue
            pair_sig = tuple(sorted([(fa, wait_a), (fb, wait_b)]))
            if pair_sig in seen_pairs:
                continue

            solver = z3.Solver()
            solver.set("timeout", 2000)

            # Active prefix events: events strictly before wait_a on fa, strictly before wait_b on fb,
            # plus parent spawn events if any. Wait events themselves are blocked acquisition requests!
            active: Dict[int, z3.ArithRef] = {}
            included: set[int] = set()
            for ev in events:
                if ev.entity_id == fa and ev.seq_idx <= wait_a:
                    included.add(ev.seq_idx)
                elif ev.entity_id == fb and ev.seq_idx <= wait_b:
                    included.add(ev.seq_idx)

            for seq_idx in sorted(included):
                active[seq_idx] = z3.Int(f"t_{seq_idx}")
                solver.add(active[seq_idx] >= 1, active[seq_idx] <= len(included) * 2)

            # Distinct logical timestamps in the synthesized witness schedule
            solver.add(z3.Distinct(list(active.values())))

            # 1. Per-fiber Program Order (PO)
            for fid in (fa, fb):
                f_seqs = [ev.seq_idx for ev in by_fiber[fid] if ev.seq_idx in included]
                for u, v in zip(f_seqs, f_seqs[1:]):
                    solver.add(active[u] < active[v])

            # 2. Task Spawn Happens-Before
            for p_seq, c_seq in spawn_edges:
                if p_seq in active and c_seq in active:
                    solver.add(active[p_seq] < active[c_seq])

            # 3. Lock Mutual Exclusion for all executed acquisitions in the prefix
            # Note: wait_a and wait_b are BLOCKED requests (not yet granted!), whereas every earlier
            # acquisition in `included - {wait_a, wait_b}` WAS granted!
            for lock_id, lock_ivs in intervals.items():
                granted = [
                    (acq, rel) for (acq, rel) in lock_ivs
                    if acq in included and acq not in (wait_a, wait_b)
                ]
                for idx1 in range(len(granted)):
                    acq1, rel1 = granted[idx1]
                    for idx2 in range(idx1 + 1, len(granted)):
                        acq2, rel2 = granted[idx2]
                        disj = []
                        if rel1 is not None and rel1 in included:
                            disj.append(active[rel1] < active[acq2])
                        if rel2 is not None and rel2 in included:
                            disj.append(active[rel2] < active[acq1])
                        if disj:
                            solver.add(z3.Or(*disj))
                        else:
                            # Both still hold the same lock in the prefix -> impossible!
                            solver.add(False)

                # Also ensure wait_a / wait_b reach the blocked acquisition point AFTER the other fiber
                # acquired the conflicting lock (and while that lock is not yet released!)
                for acq, rel in granted:
                    if lock_id == want_a and events[acq].entity_id == fb:
                        solver.add(active[acq] < active[wait_a])
                        if rel is not None and rel in included:
                            solver.add(active[wait_a] < active[rel])
                    if lock_id == want_b and events[acq].entity_id == fa:
                        solver.add(active[acq] < active[wait_b])
                        if rel is not None and rel in included:
                            solver.add(active[wait_b] < active[rel])

            if solver.check() == z3.sat:
                seen_pairs.add(pair_sig)
                model = solver.model()
                sched = sorted(
                    (
                        model[t_var].as_long(),
                        events[s_idx].entity_id,
                        events[s_idx].event_kind.name + (" [BLOCKS]" if s_idx in (wait_a, wait_b) else ""),
                        events[s_idx].target_id,
                        events[s_idx].site_id,
                    )
                    for s_idx, t_var in active.items()
                )
                results.append(PredictedDeadlock(
                    fiber_a=fa,
                    fiber_b=fb,
                    lock_held_by_a=held_a,
                    lock_wanted_by_a=want_a,
                    site_a_wait=events[wait_a].site_id,
                    lock_held_by_b=held_b,
                    lock_wanted_by_b=want_b,
                    site_b_wait=events[wait_b].site_id,
                    witness_schedule=sched,
                ))
    return results


def predict_async_toctou_z3(events: List[KeelObsEventRec]) -> List[PredictedAsyncToctou]:
    """
    Detects unguarded Read -> TASK_SUSPEND -> RESUME -> Write spans on shared entities
    (e.g., SlotMap[Wallet] / shared state) where another fiber's Write on the same
    (target_id, target_gen) can legally interleave during the suspension window.
    """
    by_fiber: Dict[int, List[KeelObsEventRec]] = {}
    spawn_edges: List[Tuple[int, int]] = []
    first_event_of_fiber: Dict[int, int] = {}

    for ev in events:
        by_fiber.setdefault(ev.entity_id, []).append(ev)
        if ev.entity_id not in first_event_of_fiber:
            first_event_of_fiber[ev.entity_id] = ev.seq_idx
    for ev in events:
        if ev.event_kind == KeelObsEventKind.TASK_SPAWN and ev.target_id in first_event_of_fiber:
            spawn_edges.append((ev.seq_idx, first_event_of_fiber[ev.target_id]))

    intervals = _extract_lock_intervals(events)

    # Identify candidate Read -> Suspend -> Write patterns within each fiber
    rsw_spans: List[Tuple[int, int, int, int, Tuple[int, int]]] = []
    for fid, fevs in by_fiber.items():
        last_reads: Dict[Tuple[int, int], int] = {}
        suspend_after_read: Dict[Tuple[int, int], int] = {}
        for ev in fevs:
            rkey = (ev.target_id, ev.target_gen)
            if ev.event_kind == KeelObsEventKind.PROBE_STATE_READ:
                last_reads[rkey] = ev.seq_idx
                suspend_after_read.pop(rkey, None)
            elif ev.event_kind == KeelObsEventKind.TASK_SUSPEND:
                for rk in list(last_reads.keys()):
                    suspend_after_read.setdefault(rk, ev.seq_idx)
            elif ev.event_kind == KeelObsEventKind.PROBE_STATE_WRITE:
                if rkey in last_reads and rkey in suspend_after_read:
                    rsw_spans.append((fid, last_reads[rkey], suspend_after_read[rkey], ev.seq_idx, rkey))
                last_reads.pop(rkey, None)
                suspend_after_read.pop(rkey, None)

    writes_by_key: Dict[Tuple[int, int], List[KeelObsEventRec]] = {}
    for ev in events:
        if ev.event_kind == KeelObsEventKind.PROBE_STATE_WRITE:
            writes_by_key.setdefault((ev.target_id, ev.target_gen), []).append(ev)

    findings: List[PredictedAsyncToctou] = []
    for victim_fid, r_idx, s_idx, w_idx, rkey in rsw_spans:
        for other_w in writes_by_key.get(rkey, []):
            if other_w.entity_id == victim_fid:
                continue

            solver = z3.Solver()
            solver.set("timeout", 2000)

            involved_fibers = {victim_fid, other_w.entity_id}
            included = [ev.seq_idx for ev in events if ev.entity_id in involved_fibers]
            t = {seq: z3.Int(f"t_{seq}") for seq in included}
            for var in t.values():
                solver.add(var >= 1, var <= len(included) * 2)
            solver.add(z3.Distinct(list(t.values())))

            # 1. Per-fiber Program Order
            for fid in involved_fibers:
                f_seqs = [ev.seq_idx for ev in by_fiber[fid]]
                for u, v in zip(f_seqs, f_seqs[1:]):
                    solver.add(t[u] < t[v])

            # 2. Spawn causality
            for p_seq, c_seq in spawn_edges:
                if p_seq in t and c_seq in t:
                    solver.add(t[p_seq] < t[c_seq])

            # 3. Lock Mutual Exclusion (if the user HAD held a per-entity lock across suspension,
            #    this constraint makes interleaving UNSAT -> zero false positives!)
            for _, lock_ivs in intervals.items():
                rel_ivs = [(a, r) for (a, r) in lock_ivs if a in t and r is not None and r in t]
                for i1 in range(len(rel_ivs)):
                    a1, r1 = rel_ivs[i1]
                    for i2 in range(i1 + 1, len(rel_ivs)):
                        a2, r2 = rel_ivs[i2]
                        solver.add(z3.Or(t[r1] < t[a2], t[r2] < t[a1]))

            # 4. Target TOCTOU Atomicity Violation condition:
            #    other_w executes strictly after victim's TASK_SUSPEND and strictly before victim's Write!
            solver.add(t[s_idx] < t[other_w.seq_idx])
            solver.add(t[other_w.seq_idx] < t[w_idx])

            if solver.check() == z3.sat:
                model = solver.model()
                sched = sorted(
                    (
                        model[t_var].as_long(),
                        events[seq].entity_id,
                        events[seq].event_kind.name,
                        events[seq].target_id,
                        events[seq].site_id,
                    )
                    for seq, t_var in t.items()
                )
                findings.append(PredictedAsyncToctou(
                    victim_fiber=victim_fid,
                    interfering_fiber=other_w.entity_id,
                    resource_key=rkey,
                    read_site_id=events[r_idx].site_id,
                    suspend_site_id=events[s_idx].site_id,
                    write_site_id=events[w_idx].site_id,
                    interfering_write_site_id=other_w.site_id,
                    witness_schedule=sched,
                ))
    return findings
