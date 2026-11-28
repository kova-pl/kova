#!/usr/bin/env python3
"""Bounded schedule checks for TraceV1 captures.

The model covers non-reentrant mutexes, ordinary non-atomic read/write events,
and an initially empty, one-slot channel with one send attempt and one close
per lifetime. Lock requests may block indefinitely. Peers point from a
receiving event to its predecessor. The input capture supplies that evidence.
"""

from collections import defaultdict
from dataclasses import dataclass
from enum import IntEnum
from functools import lru_cache
from hashlib import sha256
from itertools import combinations
import json
import os
import re
import subprocess

if __package__:
    from .proof_artifacts import ContractValidationError, predictive_vc_id, validate_capture_infeasibility
    from .trace_ingest import validate_trace
else:
    from proof_artifacts import ContractValidationError, predictive_vc_id, validate_capture_infeasibility
    from trace_ingest import validate_trace


_READ = {"read", "data_read", "probe_state_read"}
_WRITE = {"write", "data_write", "probe_state_write"}
_LOCK = {"lock_request", "lock_wait_begin", "lock_acquire", "lock_release"}
_REQUEST = {"lock_request", "lock_wait_begin"}
_CHANNEL = {"channel_send", "channel_recv", "channel_close"}
_NEEDS_PEER = {"channel_recv", "sync_recv", "task_start", "task_join", "io_complete"}
_PEER_KINDS = {"channel_recv": "channel_send", "io_complete": "io_submit",
               "sync_recv": "sync_send", "task_start": "task_spawn", "task_join": "task_complete"}
_RESOURCE = _READ | _WRITE | _LOCK | _CHANNEL | {"io_submit", "io_complete"}
_SUPPORTED = _RESOURCE | _NEEDS_PEER | {
    "note", "sync", "sync_send", "task_spawn", "task_complete",
}
_RUNTIME_MODEL = "rfc12_trace_sc_v1"
_GOAL_ASSERTION = "rfc12_goal_negated"


class _UnsatCoreEvidence(dict):
    """Frozen object evidence with legacy array-membership reads."""

    def __contains__(self, key):
        if super().__contains__(key):
            return True
        if not isinstance(key, str):
            return False
        assertions = super().get("assertions", ())
        return key in assertions or (
            key == "negated_goal" and _GOAL_ASSERTION in assertions
        )


def _digest(record):
    return sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _int(number):
    return ["int", str(number)]


def _and(*items):
    if not items:
        return ["bool", True]
    if len(items) == 1:
        return items[0]
    mid = len(items) // 2
    return ["and", _and(*items[:mid]), _and(*items[mid:])]


def _or(*items):
    if not items:
        return ["bool", False]
    if len(items) == 1:
        return items[0]
    mid = len(items) // 2
    return ["or", _or(*items[:mid]), _or(*items[mid:])]


def _predecessors(edges, roots):
    before = defaultdict(set)
    for first, second in edges:
        before[second].add(first)
    result = set(roots)
    stack = list(roots)
    while stack:
        for first in before[stack.pop()] - result:
            result.add(first)
            stack.append(first)
    return result


def _order_evidenced(event):
    source = event.get("source")
    return not (isinstance(source, dict) and source.get("order") in {"missing", "unknown"})


@dataclass(frozen=True)
class Check:
    kind: str
    focus: tuple
    cycle: tuple = ()


@dataclass(frozen=True)
class LockEdge:
    held: str
    wanted: str
    acquire: str
    attempt: str


class Schedule:
    def __init__(self, trace, input_digest=None):
        self.trace = trace
        self.events = {event["id"]: event for event in
                       sorted(trace["events"], key=lambda e: (e["task"], e["seq"]))}
        self.input_digest = input_digest or _digest(dict(trace, events=list(self.events.values())))
        self.events_by_task = defaultdict(list)
        self.edges = set()
        self.gaps = []
        self.holds = defaultdict(dict)
        self.lock_order = defaultdict(list)
        self.sends = defaultdict(list)
        self.closes = defaultdict(list)
        self.accesses = defaultdict(list)
        self.matches = {}

        if (not trace["complete"]
                or trace["producer"] == "keel-obsd" and trace["producer_version"] == "1"):
            # Schema-v1 CausalSlice is an endpoint projection. Refuse a
            # hand-built or stale record that marks it complete as well.
            self.gap("capture_incomplete", field="complete")
        if not self.events:
            self.gap("empty_capture", field="events")
        for event_id, event in self.events.items():
            self.events_by_task[event["task"]].append(event_id)
            kind, obj, peer = event["kind"], event["object"], event["peer"]
            if not _order_evidenced(event):
                self.gap("missing_task_seq", event_id, "seq")
            if kind not in _SUPPORTED:
                self.gap("unsupported_event", event_id, "kind")
            if kind in _RESOURCE and obj is None:
                self.gap("missing_object_lifetime", event_id, "object")
            if peer is not None:
                if peer not in self.events or peer == event_id:
                    self.gap("unresolved_peer", event_id, "peer")
                else:
                    self.edges.add((peer, event_id))
            elif kind in _NEEDS_PEER:
                self.gap("missing_peer", event_id, "peer")

            if kind in _PEER_KINDS and peer in self.events:
                predecessor = self.events[peer]
                if (predecessor["kind"] != _PEER_KINDS[kind]
                        or kind in _RESOURCE and predecessor["object"] != obj
                        or kind != "task_join" and (kind, peer) in self.matches):
                    self.gap("invalid_sync_match", event_id, "peer")
                else:
                    self.matches[kind, peer] = event_id
            if obj is None:
                continue
            if kind == "channel_send":
                self.sends[obj].append(event_id)
            elif kind == "channel_close":
                self.closes[obj].append(event_id)
            elif kind in _READ | _WRITE:
                self.accesses[obj].append(event_id)
        for events in [*self.closes.values(), *self.sends.values()]:
            if len(events) > 1:
                self.gap("channel_protocol_outside_bound", events[1], "object")
        for events in self.events_by_task.values():
            if all(_order_evidenced(self.events[event_id]) for event_id in events):
                self.edges.update(zip(events, events[1:]))
            self._locks(events)
        cross_task_sources = {first for first, second in self.edges
                              if self.events[first]["task"] != self.events[second]["task"]}
        for event_id, event in self.events.items():
            if event["kind"] == "task_spawn" and event_id not in cross_task_sources:
                self.gap("missing_peer", event_id, "peer")

    def gap(self, code, event_id=None, field=None):
        self.gaps.append({"code": code, "event_id": event_id, "field": field})

    def _locks(self, events):
        held = {}
        request = None
        for event_id in events:
            event = self.events[event_id]
            kind, obj = event["kind"], event["object"]
            if request is not None and (kind != "lock_acquire" or obj != request):
                self.gap("missing_lock_grant", event_id)
                request = None
            if obj is None or kind not in _LOCK:
                continue
            if kind in _REQUEST or kind == "lock_acquire" and request is None:
                for lock, acquire in held.items():
                    # A request can wait on a lock the same task already
                    # holds. A repeat acquire is instead an unsupported
                    # reentrant acquisition and is reported below.
                    if lock != obj or kind in _REQUEST:
                        self.lock_order[lock].append(LockEdge(lock, obj, acquire, event_id))
            if kind in _REQUEST:
                request = obj
            elif kind == "lock_acquire":
                if obj in held:
                    self.gap("reentrant_lock", event_id)
                held[obj] = event_id
                self.holds[obj][event_id] = None
                request = None
            elif kind == "lock_release":
                if obj not in held:
                    self.gap("missing_lock_acquire", event_id)
                else:
                    self.holds[obj][held.pop(obj)] = event_id

    def checks(self, max_cycle_paths):
        remaining = max_cycle_paths

        def cycles(start, path, visited):
            nonlocal remaining
            for edge in self.lock_order.get(path[-1].wanted if path else start, ()):
                if edge.wanted < start:
                    continue
                remaining -= 1
                if remaining < 0:
                    return
                if edge.wanted == start:
                    cycle = (*path, edge)
                    yield Check("lock_order_cycle", tuple(e.attempt for e in cycle), cycle)
                elif edge.wanted not in visited:
                    yield from cycles(start, (*path, edge), visited | {edge.wanted})
                    if remaining < 0:
                        return

        for start in sorted(self.lock_order):
            yield from cycles(start, (), {start})
            if remaining < 0:
                yield Check("cycle_search_bound", ())
                break

        for obj in sorted(self.accesses):
            for first, second in combinations(self.accesses[obj], 2):
                a, b = self.events[first], self.events[second]
                if a["task"] != b["task"] and {a["kind"], b["kind"]} & _WRITE:
                    yield Check("data_race", (first, second))
        for obj in sorted(self.sends.keys() & self.closes.keys()):
            for send in self.sends[obj]:
                for close in self.closes[obj]:
                    yield Check("channel_close", (send, close))

    def vc(self, check, bound, *, partial=False, encode=True):
        events = list(self.events) if encode else []
        pos = {event_id: ["v", f"step_{index}"] for index, event_id in enumerate(events)}
        premises = []

        def add(basis, ref, expr):
            premises.append({"id": f"p{len(premises)}", "basis": basis, "ref": ref, "expr": expr})

        def active(event_id):
            return ["le", _int(0), pos[event_id]]

        def before(a, b):
            return ["lt", pos[a], pos[b]]

        def when(event_id, expr):
            return ["implies", active(event_id), expr] if partial else expr

        for event_id in events:
            add("semantics", event_id,
                _and(["le", _int(-1 if partial else 0), pos[event_id]],
                     ["lt", pos[event_id], _int(len(events))]))
        for first, second in combinations(events, 2):
            distinct = ["not", ["eq", pos[first], pos[second]]]
            add("semantics", f"{first} -> {second}",
                when(first, when(second, distinct)))
        for first, second in sorted(self.edges) if encode else ():
            order = before(first, second)
            add("observation", f"{first} -> {second}",
                when(second, _and(active(first), order) if partial else order))
        for obj, holds in self.holds.items() if encode else ():
            for (a, release_a), (b, release_b) in combinations(holds.items(), 2):
                ways = [
                    _and(active(release), before(release, acquire))
                    for release, acquire in [(release_a, b), (release_b, a)] if release is not None
                ]
                add("semantics", obj, when(a, when(b, _or(*ways))))
        for (kind, send), recv in self.matches.items() if encode else ():
            if kind == "channel_recv":
                for close in self.closes[self.events[send]["object"]]:
                    add("semantics", recv, when(recv, when(close, before(send, close))))

        goal = ["bool", True]
        if partial:
            # A deadlock is a reachable prefix ending with each request blocked
            # by the designated owner. A suffix cannot run past a blocked task.
            constraints = []
            wait_by_lock = {edge.held: edge for edge in check.cycle}
            for edge in check.cycle:
                attempt = edge.attempt
                task = self.events[attempt]["task"]
                for later in self.events_by_task[task]:
                    if self.events[later]["seq"] > self.events[attempt]["seq"]:
                        constraints.append(["not", active(later)])
                owner = wait_by_lock[edge.wanted]
                release = self.holds[edge.wanted][owner.acquire]
                constraints.extend([active(attempt), active(owner.acquire), before(owner.acquire, attempt)])
                if release is not None:
                    constraints.append(["not", active(release)])
            goal = ["not", _and(*constraints)]
        elif check.kind == "channel_close":
            send, close = check.focus
            goal = before(send, close)
        elif check.kind == "data_race":
            first, second = check.focus
            if (first not in _predecessors(self.edges, [second])
                    and second not in _predecessors(self.edges, [first])):
                goal = ["not", _or(
                    ["eq", ["add", pos[first], _int(1)], pos[second]],
                    ["eq", ["add", pos[second], _int(1)], pos[first]],
                )]
        elif check.kind == "async_toctou":
            _, suspended, intervening, write = check.focus
            goal = ["not", _and(before(suspended, intervening), before(intervening, write))]

        origin = {"build_id": self.trace["build_id"], "input_digest": self.input_digest,
                  "event_ids": events, "focus_event_ids": list(check.focus),
                  "complete": self.trace["complete"], "runtime_model": _RUNTIME_MODEL}
        vc = {"version": 1, "scope": "trace", "profile": "QF_LIA",
              "origin": origin, "symbols": {value[1]: "Int" for value in pos.values()},
              "premises": premises, "goal": goal, "bound": {**bound, "max_steps": len(events)}}
        return dict(vc, id=predictive_vc_id(check.kind, vc))

    def replay(self, schedule, check):
        """Check progress and recover the causal dependencies of this schedule."""
        present = set(schedule)
        position = {event_id: index for index, event_id in enumerate(schedule)}
        edges = {(first, second) for first, second in self.edges if second in present}
        if any(first not in present or position[first] >= position[second] for first, second in edges):
            return None
        holders, last_release, waits, sends = {}, {}, {}, {}
        closed = set()
        owner_by_lock = {edge.held: edge.acquire for edge in check.cycle}
        blocked = {edge.attempt: owner_by_lock[edge.wanted] for edge in check.cycle}
        for event_id in schedule:
            event = self.events[event_id]
            obj, kind, task = event["object"], event["kind"], event["task"]
            if task in waits:
                return None
            if kind == "lock_acquire":
                if obj in holders:
                    return None
                if obj in last_release:
                    edges.add((last_release[obj], event_id))
                holders[obj] = event_id
            elif kind == "lock_release":
                acquire = holders.pop(obj, None)
                if acquire is None or self.events[acquire]["task"] != task:
                    return None
                last_release[obj] = event_id
            elif event_id in blocked:
                acquire = holders.get(obj)
                if acquire != blocked[event_id]:
                    return None
                edges.add((acquire, event_id))
                waits[task] = self.events[acquire]["task"]
            elif kind == "channel_close":
                closed.add(obj)
            elif kind == "channel_send":
                sends[event_id] = "closed" if obj in closed else "sent"
            elif kind == "channel_recv" and sends.get(event["peer"]) != "sent":
                return None
        if check.kind == "lock_order_cycle":
            if set(waits) != set(waits.values()) or len(waits) != len(blocked):
                return None
        elif check.kind == "channel_close":
            if sends.get(check.focus[0]) != "closed":
                return None
        elif check.kind == "data_race":
            first, second = check.focus
            if (first in _predecessors(edges, [second]) or second in _predecessors(edges, [first])
                    or abs(position[first] - position[second]) != 1):
                return None
        elif check.kind == "async_toctou":
            _, suspended, intervening, write = check.focus
            if not position[suspended] < position[intervening] < position[write]:
                return None
        return edges, {"blocked_tasks": waits, "send_outcomes": sends}


_SMT_OPERATORS = {"and": "and", "or": "or", "implies": "=>", "eq": "=",
                  "lt": "<", "le": "<=", "add": "+", "sub": "-", "not": "not", "ite": "ite"}


def _smt(expr, names):
    op, *args = expr
    if op == "v":
        return names[args[0]]
    if op == "int":
        value = int(args[0])
        return str(value) if value >= 0 else f"(- {-value})"
    if op == "bool":
        return "true" if args[0] else "false"
    if op == "mul_const":
        return f"(* {_smt(args[0], names)} {_smt(['int', args[1]], names)})"
    return f"({_SMT_OPERATORS[op]} {' '.join(_smt(arg, names) for arg in args)})"


def _query(vc, *, negate_goal=False):
    names = {name: f"s{index}" for index, name in enumerate(vc["symbols"])}
    lines = ["(set-option :print-success false)", "(set-option :produce-models true)",
             "(set-option :produce-unsat-cores true)", "(set-logic QF_LIA)"]
    lines.extend(f"(declare-const {names[name]} {sort})" for name, sort in vc["symbols"].items())
    for index, premise in enumerate(vc["premises"]):
        lines.append(f"(assert (! {_smt(premise['expr'], names)} :named a{index}))")
    if negate_goal:
        lines.append(f"(assert (! (not {_smt(vc['goal'], names)}) :named negated_goal))")
    return "\n".join([*lines, "(check-sat)", ""]), names


@lru_cache(maxsize=None)
def _solver_version(binary):
    try:
        run = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode != 0:
        return None
    text = (run.stdout or run.stderr).strip().splitlines()
    return text[0] if text else None


def _solver_identity(command, timeout_ms):
    binary = command[0]
    return {
        "binary": binary,
        "path": binary,
        "version": _solver_version(binary),
        "options": list(command[1:]),
        "timeout_seconds": timeout_ms / 1000,
    }


class SolverFailure(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _z3(query, timeout_ms, evidence):
    evidence["queries"].append(query)
    command = [os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3"), "-smt2", "-in"]
    evidence["solver"] = {**_solver_identity(command, timeout_ms), "command": command}
    try:
        run = subprocess.run(command, input=query, capture_output=True, text=True, check=False,
                             timeout=timeout_ms / 1000)
    except subprocess.TimeoutExpired as failure:
        evidence["timeout"] = True
        evidence["transcript"].append({
            "stdout": (failure.stdout or b"").decode(errors="replace"),
            "stderr": (failure.stderr or b"").decode(errors="replace"),
            "returncode": None,
        })
        raise SolverFailure("unknown", "solver_timeout") from failure
    except OSError as failure:
        raise SolverFailure("error", str(failure)) from failure
    evidence["transcript"].append({"stdout": run.stdout, "stderr": run.stderr,
                                    "returncode": run.returncode})
    status, _, payload = run.stdout.strip().partition("\n")
    if (run.returncode or run.stderr.strip() or status not in {"sat", "unsat", "unknown"}
            or "(error" in payload):
        raise SolverFailure("error", "invalid_solver_response")
    return status, payload.strip()


def _check_sat(query, timeout_ms, evidence):
    status, payload = _z3(query, timeout_ms, evidence)
    if payload:
        raise SolverFailure("error", "unexpected_solver_output")
    return status


def _model(query, names, timeout_ms, evidence):
    values_query = f"(get-value ({' '.join(names.values())}))\n" if names else ""
    status, payload = _z3(query + values_query, timeout_ms, evidence)
    if status != "sat":
        raise SolverFailure("error", "solver_model_disagreement")
    if not names and not payload:
        return {}
    pair = re.compile(r"\(\s*(s[0-9]+)\s+(\d+|\(-\s+\d+\))\s*\)")
    if not payload.startswith("(") or not payload.endswith(")") or pair.sub("", payload[1:-1]).strip():
        raise SolverFailure("error", "invalid_solver_model")
    entries = pair.findall(payload[1:-1])
    if len(entries) != len(names) or {key for key, _ in entries} != set(names.values()):
        raise SolverFailure("error", "incomplete_solver_model")
    values = {key: -int(value[2:-1]) if value.startswith("(-") else int(value)
              for key, value in entries}
    return {name: values[symbol] for name, symbol in names.items()}


def _core(query, vc, timeout_ms, evidence):
    status, payload = _z3(query + "(get-unsat-core)\n", timeout_ms, evidence)
    if status != "unsat" or not re.fullmatch(r"\([\w\s]*\)", payload):
        raise SolverFailure("error", "invalid_solver_core")
    labels = {
        f"a{index}": (f"rfc12_premise_{index}", premise["id"])
        for index, premise in enumerate(vc["premises"])
    }
    labels["negated_goal"] = (_GOAL_ASSERTION, None)
    assertions = []
    premise_ids = []
    seen = set()
    try:
        for label in payload[1:-1].split():
            if label in seen or label not in labels:
                raise KeyError(label)
            seen.add(label)
            assertion, premise_id = labels[label]
            assertions.append(assertion)
            if premise_id is not None:
                premise_ids.append(premise_id)
    except KeyError as failure:
        raise SolverFailure("error", "unknown_solver_core_label") from failure
    if not assertions:
        raise SolverFailure("error", "empty_solver_core")
    evidence["unsat_core"] = _UnsatCoreEvidence(
        assertions=assertions,
        premise_ids=premise_ids,
        includes_negated_goal=_GOAL_ASSERTION in assertions,
        minimal=False,
        deletion_checks=[],
    )


def _feasible(vc, evidence):
    timeout_ms = vc["bound"]["timeout_ms"]
    evidence.update(queries=[], transcript=[])
    feasible, _ = _query(vc)
    feasibility = _check_sat(feasible, timeout_ms, evidence)
    evidence["feasibility"] = {"status": feasibility}
    if feasibility == "unsat":
        _core(feasible, vc, timeout_ms, evidence)
    return feasibility


def _solve(vc, evidence):
    feasibility = _feasible(vc, evidence)
    if feasibility != "sat":
        return _inconclusive_feasibility(feasibility)
    timeout_ms = vc["bound"]["timeout_ms"]
    query, names = _query(vc, negate_goal=True)
    violation = _check_sat(query, timeout_ms, evidence)
    evidence["refutation"] = {"status": violation}
    if violation == "unknown":
        return "unknown", "solver_search_unknown"
    if violation == "unsat":
        _core(query, vc, timeout_ms, evidence)
        return "no_witness_within_bound", "bounded_schedule_unsat"
    evidence["model"] = _model(query, names, timeout_ms, evidence)
    return "witness", "bounded_schedule_sat"


def _inconclusive_feasibility(feasibility):
    if feasibility == "unknown":
        return "unknown", "solver_feasibility_unknown"
    return "infeasible", "infeasible_schedule_premises"


def _validated_slice(schedule, vc, check, model):
    ranks = [model[name] for name in vc["symbols"]]
    active = [rank for rank in ranks if rank >= 0]
    if (any(rank < (-1 if check.cycle else 0) or rank >= len(ranks) for rank in ranks)
            or len(active) != len(set(active))):
        raise SolverFailure("error", "invalid_witness_positions")
    order = [event_id for rank, event_id in sorted(zip(ranks, schedule.events)) if rank >= 0]
    if not set(check.focus).issubset(order):
        raise SolverFailure("error", "witness_missing_focus")
    replay = schedule.replay(order, check)
    if replay is None:
        raise SolverFailure("error", "witness_failed_model_replay")
    causal, _ = replay
    keep = _predecessors(causal, check.focus)
    reduced = [event_id for event_id in order if event_id in keep]
    replay = schedule.replay(reduced, check)
    if replay is None:
        raise SolverFailure("error", "witness_slice_failed_model_replay")
    causal, choices = replay
    return {
        "events": [schedule.events[event_id] for event_id in reduced],
        "edges": [list(edge) for edge in sorted(causal)],
        "bound": vc["bound"],
        "choices": choices,
        "replay": {"validated": True, "kind": "runtime_model"},
    }


def _report(schedule, check, bound, *, solve=True):
    explicit_waits = (
        check.cycle and len({schedule.events[e.attempt]["task"] for e in check.cycle}) == len(check.cycle)
        and all(schedule.events[e.attempt]["kind"] in _REQUEST for e in check.cycle)
    )
    vc = schedule.vc(check, bound, partial=bool(explicit_waits), encode=solve)
    evidence = {}
    if check.kind != "schedule":
        evidence["candidate"] = {"kind": check.kind, "event_ids": list(check.focus)}
    if check.cycle:
        evidence["candidate"]["lock_order"] = [vars(edge) for edge in check.cycle]
    status, reason = "unknown", "missing_trace_evidence"
    if schedule.gaps:
        evidence["gaps"] = schedule.gaps
    elif not solve:
        reason = "search_bound_exceeded"
    elif check.cycle and not explicit_waits:
        reason = "lock_order_cycle_candidate"
    else:
        try:
            if explicit_waits:
                # A contradictory full trace cannot provide a sound starting
                # point for a partially active schedule.
                full = schedule.vc(Check("schedule", ()), bound)
                capture = {"vc": full, "vc_id": full["id"]}
                evidence["capture_feasibility"] = capture
                feasibility = _feasible(full, capture)
                if feasibility == "sat":
                    status, reason = _solve(vc, evidence)
                elif feasibility == "unsat":
                    validate_capture_infeasibility(vc, capture)
                    status, reason = "unknown", "infeasible_capture_premises"
                else:
                    status, reason = _inconclusive_feasibility(feasibility)
            else:
                status, reason = _solve(vc, evidence)
            if status == "witness":
                evidence["witness"] = _validated_slice(schedule, vc, check, evidence["model"])
                reason = {"lock_order_cycle": "reachable_blocked_state",
                          "data_race": "unordered_conflict_candidate",
                          "async_toctou": "interleaved_write",
                          "channel_close": "close_before_send"}[check.kind]
            elif status == "no_witness_within_bound" and check.kind == "schedule":
                reason = "no_conflicting_operations"
        except ContractValidationError as failure:
            status, reason = "error", str(failure)
        except SolverFailure as failure:
            status, reason = failure.status, str(failure)
    return {"vc": vc, "result": {"version": 1, "vc_id": vc["id"], "scope": "trace",
                                  "status": status, "reason": reason, "evidence": evidence}}


def hunt_concurrency(trace, *, max_events=64, max_checks=128, max_cycle_paths=2048, timeout_ms=2000,
                     input_digest=None):
    """Return VCV1 and ResultV1 records, with an optional original capture digest."""
    validate_trace(trace)
    limits = {"max_events": max_events, "max_checks": max_checks,
              "max_cycle_paths": max_cycle_paths, "timeout_ms": timeout_ms}
    if any(type(value) is not int or value <= 0 for value in limits.values()):
        raise ValueError("concurrency search bounds must be positive integers")
    if input_digest is not None and (not isinstance(input_digest, str)
                                     or not re.fullmatch(r"[0-9a-f]{64}", input_digest)):
        raise ValueError("input_digest must be a SHA-256 hex digest")
    schedule = Schedule(trace, input_digest)
    if len(trace["events"]) > max_events:
        return [_report(schedule, Check("schedule", ()), limits, solve=False)]
    reports = []
    for index, check in enumerate(schedule.checks(max_cycle_paths)):
        if index == max_checks:
            reports.append(_report(schedule, Check("schedule", ()), limits, solve=False))
            break
        reports.append(_report(schedule, check, limits, solve=(check.kind != "cycle_search_bound")))
    return reports or [_report(schedule, Check("schedule", ()), limits)]


class KeelObsEventKind(IntEnum):
    """Event numbers used by the prototype fixtures."""
    TASK_SPAWN = 10
    TASK_PARK = 11
    TASK_YIELD = 12
    TASK_SUSPEND = 13
    TASK_RESUME = 14
    TASK_COMPLETE = 16
    LOCK_CONTENDED = 21
    LOCK_ACQUIRE = 22
    LOCK_RELEASE = 23
    LOCK_REQUEST = 0x104
    IO_SUBMIT = 24
    IO_COMPLETE = 27
    # Ephemeral probe scalar state events (--probe / Flight Recorder)
    PROBE_STATE_READ = 101
    PROBE_STATE_WRITE = 102


@dataclass(frozen=True)
class KeelObsEventRec:
    """Scalar records used by the prototype fixtures."""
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
    witness_schedule: list[tuple[int, int, str, int, int]]  # (order, fiber, kind, target, site_id)


@dataclass(frozen=True)
class PredictedAsyncToctou:
    victim_fiber: int
    interfering_fiber: int
    resource_key: tuple[int, int]  # (target_id, target_gen)
    read_site_id: int
    suspend_site_id: int
    write_site_id: int
    interfering_write_site_id: int
    witness_schedule: list[tuple[int, int, str, int, int]]


def _prototype_trace(records, *, infer_lock_requests=False):
    """Adapt the original synthetic demo records to the bounded model.

    The legacy demo predates explicit lock-request events. For compatibility,
    its lock-order fixtures may infer a blocked attempt immediately before an
    acquisition made while the task already holds another lock. This inference
    is confined to the prototype adapter; TraceV1 itself remains evidence-only.
    """
    events, first, held_by_task = [], {}, defaultdict(set)
    for record in sorted(records, key=lambda item: item.seq_idx):
        name = record.event_kind.name.lower()
        task = f"task:{record.entity_id}@{record.generation}"
        first.setdefault((record.entity_id, record.generation), len(events))
        domain = "lock" if name in _LOCK else "handle"
        obj = f"{domain}:{record.target_id}@{record.target_gen}" if name in _LOCK | _READ | _WRITE else None
        kind = name if name in _SUPPORTED else "note"
        seq = record.seq_idx * 2
        if (infer_lock_requests and name == "lock_acquire"
                and held_by_task[task] and obj not in held_by_task[task]):
            events.append({
                "id": f"{record.seq_idx}:request", "task": task, "seq": seq - 1,
                "kind": "lock_request", "object": obj, "peer": None,
                "source": f"site:{record.site_id}",
            })
        events.append({"id": str(record.seq_idx), "task": task, "seq": seq,
                       "kind": kind, "object": obj, "peer": None, "source": f"site:{record.site_id}"})
        if kind == "lock_acquire":
            held_by_task[task].add(obj)
        elif kind == "lock_release":
            held_by_task[task].discard(obj)
    complete = True
    for record in records:
        if record.event_kind == KeelObsEventKind.TASK_SPAWN:
            child = first.get((record.target_id, record.target_gen))
            if child is None or events[child]["peer"] is not None:
                complete = False
            else:
                events[child]["peer"] = str(record.seq_idx)
    return {"version": 1, "producer": "legacy-prototype", "producer_version": "1",
            "build_id": "rfc12-prototype-demo", "complete": complete, "events": events}


def _prototype_schedule(result, records):
    by_id = {str(record.seq_idx): record for record in records}
    schedule = []
    for step, event in enumerate(result["evidence"]["witness"]["events"]):
        record = by_id[event["id"].split(":", 1)[0]]
        kind = event["kind"].upper()
        if event["kind"] in _REQUEST:
            kind += " [BLOCKS]"
        schedule.append((step, record.entity_id, kind, record.target_id, record.site_id))
    return schedule


def predict_lock_deadlocks_z3(events: list[KeelObsEventRec]) -> list[PredictedDeadlock]:
    """Return confirmed two-task deadlock witnesses for prototype fixtures."""
    records = {str(record.seq_idx): record for record in events}
    deadlocks = []
    for report in hunt_concurrency(_prototype_trace(events, infer_lock_requests=True)):
        result = report["result"]
        if result["reason"] != "reachable_blocked_state":
            continue
        edges = result["evidence"]["candidate"]["lock_order"]
        if len(edges) != 2:
            continue
        first, second = (records[edge["attempt"].split(":", 1)[0]] for edge in edges)
        deadlocks.append(PredictedDeadlock(
            first.entity_id, second.entity_id, second.target_id, first.target_id, first.site_id,
            first.target_id, second.target_id, second.site_id, _prototype_schedule(result, events),
        ))
    return deadlocks


def predict_async_toctou_z3(events: list[KeelObsEventRec]) -> list[PredictedAsyncToctou]:
    """Check the prototype's synthetic read/suspend/write markers."""
    capture = _prototype_trace(events)
    validate_trace(capture)
    bound = {"max_events": 64, "max_checks": 128, "timeout_ms": 2000}
    if len(events) > bound["max_events"]:
        return []
    schedule = Schedule(capture)
    records = {str(record.seq_idx): record for record in events}
    result = []
    checked = 0
    for task_events in schedule.events_by_task.values():
        reads, suspends = {}, {}
        for event_id in task_events:
            record = records[event_id]
            kind, obj = record.event_kind, schedule.events[event_id]["object"]
            if kind == KeelObsEventKind.PROBE_STATE_READ:
                reads[obj] = event_id
                suspends.pop(obj, None)
            elif kind == KeelObsEventKind.TASK_SUSPEND:
                for resource in reads:
                    suspends.setdefault(resource, event_id)
            elif kind == KeelObsEventKind.PROBE_STATE_WRITE:
                read, suspended = reads.pop(obj, None), suspends.pop(obj, None)
                if read is None or suspended is None:
                    continue
                for other_id in schedule.accesses[obj]:
                    other = records[other_id]
                    if (schedule.events[other_id]["task"] == schedule.events[event_id]["task"]
                            or other.event_kind != KeelObsEventKind.PROBE_STATE_WRITE):
                        continue
                    if checked == bound["max_checks"]:
                        return result
                    checked += 1
                    check = Check("async_toctou", (read, suspended, other_id, event_id))
                    finding = _report(schedule, check, bound)["result"]
                    if finding["status"] == "witness":
                        result.append(PredictedAsyncToctou(
                            record.entity_id, other.entity_id, (record.target_id, record.target_gen),
                            records[read].site_id, records[suspended].site_id, record.site_id,
                            other.site_id, _prototype_schedule(finding, events),
                        ))
    return result
