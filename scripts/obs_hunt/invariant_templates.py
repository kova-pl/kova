#!/usr/bin/env python3
"""
Keel RFC-0012 Pillar 1: Dynamic Invariant Miner & Anti-Noise Rule Template Library.

Consumes lightweight runtime function entry/exit samples (collected via RFC-0006
`--probe` or `rt_obs_stub` Flight Recorder) and mines high-confidence, dimensionally
type-safe candidate contracts across all 4 backend domains (T1-T12) for Why3 `.mlcfg`
counterexample hunting.
"""

from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import json
from enum import Enum
from itertools import combinations
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple


class SemanticDim(str, Enum):
    """Orthogonal semantic dimensions used by Gate 1 to block spurious cross-domain formulas."""
    MONEY_AMOUNT = "money_amount"     # *_cents, *_price, *_paid, *_voucher, *_coupon, *_fee, *_balance, *_total
    QUOTA_COUNT = "quota_count"       # *_qty, *_count, *_limit, *_reserved, *_committed, *_used
    INDEX_LEN = "index_len"           # *_len, *_idx, *_offset, *_size
    STATE_ENUM = "state_enum"         # enum tags, *_state, *_status
    HANDLE_GEN = "handle_gen"         # SlotMap Handle / slot generation integers
    VERSION_EPOCH = "version_epoch"   # *_version, *_epoch, *_seq
    OPAQUE_ID = "opaque_id"           # *_id, *_uid (strictly barred from arithmetic templates)


@dataclass(frozen=True)
class FieldSpec:
    name: str
    dim: SemanticDim
    role: str  # "in", "out", "pre_state", "post_state"


@dataclass(frozen=True)
class MinedInvariant:
    template_id: str          # T1 .. T12
    domain: str               # "ledger" | "state" | "collection" | "quota"
    expl_tag: str             # Why3 [@expl:...] identifier
    keel_expr: str            # Human/Agent-readable Keel @ensures / @requires expression
    whyml_expr: str           # Emitted Why3 / MLCFG predicate
    priority: int             # Used by Gate 4 subsumption pruning
    check_fn: Callable[[Dict[str, Any], Dict[str, Any]], bool]
    expr: list
    sample_status: str = "Ok"
    basis: str = field(default="observation", init=False)
    scope: str = field(default="trace", init=False)
    applies_fn: Optional[Callable[[Dict[str, Any]], bool]] = field(
        default=None, repr=False, compare=False,
    )
    replay_applicability: Optional[str] = None
    replay_key: Optional[str] = None
    replay_guard: Optional[list] = None


@dataclass(frozen=True)
class InputEnvelope:
    bounds: Dict[str, Tuple[int, int]]
    pairwise_le: List[Tuple[str, str]]
    basis: str = field(default="observation", init=False)
    scope: str = field(default="trace", init=False)


def _digest(record):
    return sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _integer(value):
    return ["int", str(value)]


def _in(name):
    return ["v", f"in.{name}"]


def _out(name):
    return ["v", f"out.{name}"]


def _fold(op, expressions):
    """Build a balanced binary expression using only v1 operators."""
    if not expressions:
        return ["bool", op == "and"]
    if len(expressions) == 1:
        return expressions[0]
    middle = len(expressions) // 2
    return [op, _fold(op, expressions[:middle]), _fold(op, expressions[middle:])]


def _variables(expr):
    if expr[0] == "v":
        return {expr[1]}
    return set().union(*(_variables(arg) for arg in expr[1:] if isinstance(arg, list)))


def _contains_expression(expr, needle):
    if expr == needle:
        return True
    if isinstance(expr, list):
        return any(_contains_expression(item, needle) for item in expr if isinstance(item, list))
    return False


def _name_tokens(name):
    return {token for token in name.lower().replace("-", "_").split("_") if token}


def _is_acyclic(edges):
    nodes = {node for edge in edges for node in edge}
    incoming = {node: 0 for node in nodes}
    outgoing = {node: [] for node in nodes}
    for source, target in edges:
        outgoing[source].append(target)
        incoming[target] += 1
    ready = [node for node in nodes if incoming[node] == 0]
    visited = 0
    while ready:
        node = ready.pop()
        visited += 1
        for target in outgoing[node]:
            incoming[target] -= 1
            if incoming[target] == 0:
                ready.append(target)
    return visited == len(nodes)


def _is_occupancy_name(name):
    return bool(_name_tokens(name) & {"occupied", "occupancy", "live", "alive", "valid"})


def _is_live(value):
    return value is True or (isinstance(value, int) and value != 0)


def _normalize_candidate_scalars(values):
    """Normalize observable booleans to the Int encoding used by VCV1 goals."""
    normalized = {}
    for name, value in values.items():
        if type(value) is bool:
            value = int(value)
        if type(value) is int:
            normalized[name] = value
    return normalized


_IDEMPOTENCY_TOKENS = {
    "idempotency", "idempotent", "request", "req", "dedup", "message",
    "msg", "operation", "op", "correlation", "key", "token",
}

_REPLAY_MARKER_NAMES = {
    "replay", "replayed", "is_replay", "is_replayed", "replay_flag",
    "is_retry", "is_retried", "retry_flag", "duplicate", "is_duplicate",
}

_REPLAY_FLAG = "__replay"


def _replay_condition(field):
    return ["not", ["eq", _in(field), _integer(0)]]


def _normalize_replay_condition(expr):
    # VCV1 represents a nonzero test as a negated equality.
    match expr:
        case ["not", ["eq", ["int", "0"], ["v", str(name)]]] if name.startswith("in."):
            return _replay_condition(name.removeprefix("in."))
    return expr


def _replay_marker_fields(fields):
    return [
        field.name for field in fields
        if field.role in ("in", "pre_state")
        and field.dim != SemanticDim.OPAQUE_ID
        and field.name.lower() in _REPLAY_MARKER_NAMES
    ]


def _replay_key_candidates(fields):
    opaque_inputs = [
        field.name for field in fields
        if field.role in ("in", "pre_state") and field.dim == SemanticDim.OPAQUE_ID
    ]
    return sorted(
        dict.fromkeys(opaque_inputs),
        key=lambda name: (
            0 if _name_tokens(name) & _IDEMPOTENCY_TOKENS else 1,
            opaque_inputs.index(name),
        ),
    )


def _select_replay_source(fields, samples):
    ok_samples = [sample for sample in samples if sample.get("status", "Ok") == "Ok"]
    for marker in _replay_marker_fields(fields):
        values = [sample["in"][marker] for sample in ok_samples if marker in sample.get("in", {})]
        if all(type(value) in (bool, int) and value in (0, 1) for value in values) and any(values):
            return "explicit_marker", marker, marker
    for key in _replay_key_candidates(fields):
        if not _name_tokens(key) & _IDEMPOTENCY_TOKENS:
            continue
        groups: Dict[Any, List[Dict[str, Any]]] = {}
        for sample in ok_samples:
            values = sample.get("in", {})
            if key in values:
                groups.setdefault(values[key], []).append(sample)
        if any(len(group) > 1 for group in groups.values()):
            return "matched_key", _REPLAY_FLAG, key
    return None


def _annotate_replay_samples(fields, samples):
    """Carry replay applicability alongside each captured sample."""
    samples = list(samples)
    source = _select_replay_source(fields, samples)
    if source is None:
        return samples
    method, _guard_field, replay_key = source
    flags = []
    seen = set()
    for sample in samples:
        values = sample.get("in", {})
        if sample.get("status", "Ok") != "Ok":
            flags.append(0)
            continue
        if method == "explicit_marker":
            flags.append(int(_is_live(values.get(replay_key))))
            continue
        if replay_key not in values:
            flags.append(0)
            continue
        try:
            flags.append(int(values[replay_key] in seen))
            seen.add(values[replay_key])
        except TypeError:
            flags.append(0)
    annotated = []
    for sample, flag in zip(samples, flags):
        values = dict(sample.get("in", {}))
        values[_REPLAY_FLAG] = flag
        annotated.append({**sample, "in": values})
    return annotated


def _select_occupancy(generation_names, occupancy_names):
    for generation in generation_names:
        prefix = generation.lower().split("_", 1)[0]
        for name in occupancy_names:
            if name.lower().split("_", 1)[0] == prefix:
                return name
    return occupancy_names[0] if occupancy_names else None


def _program_candidate_goal(candidate, compiler_symbols):
    goal, sorts = candidate["goal"], candidate["symbols"]
    if candidate["id"].startswith(("candidate:handle_gen_match_", "candidate:handle_gen_mono_")):
        match goal:
            case ["or", ["eq", ["v", str(name)], ["int", "0"]], condition]:
                if (sorts.get(name) == "Int" and compiler_symbols.get(name) == "Bool"
                        and name not in _variables(condition)):
                    # The trace encodes false as zero. Bind the guard to the program Bool.
                    return ["or", ["not", ["v", name]], condition], {**sorts, name: "Bool"}
    return goal, sorts


def establishment_vc(candidate, compiler_vc):
    """Use an independently produced program VC's context to test a conjecture.

    The compiler supplies the operation, symbol interpretation and premises.
    A candidate can only supply the goal. The caller must solve the returned
    obligation and validate dependencies through the program backend.
    """
    if (candidate["version"] != 1 or candidate["scope"] != "trace"
            or candidate["origin"].get("basis") != "observation"
            or compiler_vc["version"] != 1 or compiler_vc["scope"] != "program"
            or compiler_vc["bound"] is not None
            or compiler_vc["origin"]["build_id"] != candidate["origin"]["build_id"]
            or compiler_vc["profile"] != candidate["profile"]
            or type(candidate["origin"].get("complete")) is not bool
            or not isinstance(candidate["bound"], dict) or not candidate["bound"]):
        raise ValueError("expected an observation and an independent program context for its build")
    replay = candidate["origin"].get("replay")
    if replay is not None:
        if not isinstance(replay, dict):
            raise ValueError("replay candidates require an explicit replay guard")
        applicability = replay.get("applicability")
        field = _REPLAY_FLAG if applicability == "matched_key" else replay.get("key")
        goal = candidate["goal"]
        if (applicability not in ("matched_key", "explicit_marker")
                or not isinstance(field, str) or not field
                or replay.get("guard") != _replay_condition(field)
                or not isinstance(goal, list) or len(goal) != 3
                or goal[:2] != ["implies", replay["guard"]]):
            raise ValueError("replay candidates require the recorded replay guard as antecedent")
        if not any(premise["basis"] == "path"
                   and _normalize_replay_condition(premise["expr"]) == replay["guard"]
                   for premise in compiler_vc["premises"]):
            raise ValueError("the program context must bind the replay guard to a compiler path condition")
    elif "idempotent_replay" in candidate["id"]:
        raise ValueError("replay candidates require an explicit replay guard")
    program_goal, sorts = _program_candidate_goal(candidate, compiler_vc["symbols"])
    if any(name not in sorts or compiler_vc["symbols"].get(name) != sorts[name]
           for name in _variables(program_goal)):
        raise ValueError("the program context does not establish the candidate's symbol sorts")
    for premise in candidate["premises"]:
        if (premise["basis"] != "observation"
                or _contains_expression(premise["expr"], candidate["goal"])):
            raise ValueError("candidate establishment cannot assume the observation")
    premise_ids = set()
    for premise in compiler_vc["premises"]:
        if premise["id"] in premise_ids:
            raise ValueError("duplicate program premise ID")
        premise_ids.add(premise["id"])
        if premise["basis"] not in {"semantics", "path", "contract", "proved"}:
            raise ValueError("candidate establishment cannot assume the observation")
        if (_contains_expression(premise["expr"], candidate["goal"])
                or _contains_expression(premise["expr"], program_goal)):
            raise ValueError("candidate establishment cannot assume the observation")
    vc = deepcopy(compiler_vc)
    vc["goal"] = deepcopy(program_goal)
    vc["id"] = f"establish:{_digest(vc)}"
    return vc



def infer_semantic_dim(name: str, explicit: Optional[SemanticDim] = None) -> SemanticDim:
    if explicit is not None:
        return explicit
    lower = name.lower()
    if lower in ("id", "uid") or lower.endswith(("_id", "_uid")):
        return SemanticDim.OPAQUE_ID
    if any(tok in lower for tok in ("cents", "price", "paid", "voucher", "coupon", "fee", "balance", "refund", "total")):
        return SemanticDim.MONEY_AMOUNT
    if any(tok in lower for tok in ("qty", "count", "limit", "reserved", "committed", "used", "cap")):
        return SemanticDim.QUOTA_COUNT
    if any(tok in lower for tok in ("len", "idx", "offset", "size")):
        return SemanticDim.INDEX_LEN
    if any(tok in lower for tok in ("state", "status")):
        return SemanticDim.STATE_ENUM
    if any(tok in lower for tok in ("gen",)):
        return SemanticDim.HANDLE_GEN
    if any(tok in lower for tok in ("version", "epoch", "seq")):
        return SemanticDim.VERSION_EPOCH
    return SemanticDim.QUOTA_COUNT


class DynamicInvariantMiner:
    """
    12-Template Backend Specification Miner (T1-T12) with 4-Stage Anti-Noise Filtering:
      Gate 1: Dimensional Homogeneity (never mix OPAQUE_ID with MONEY_AMOUNT / QUOTA_COUNT)
      Gate 2: Minimum Support (N >= min_support) & Input Value Entropy (distinct >= min_distinct)
      Gate 3: 100% Empirical Satisfaction over observed normal traces
      Gate 4: Logical Subsumption & Top-K Budget Pruning
    """

    def __init__(self, min_support: int = 32, min_distinct: int = 3, max_postconditions: int = 10) -> None:
        self.min_support = min_support
        self.min_distinct = min_distinct
        self.max_postconditions = max_postconditions

    def _has_entropy(self, samples: Sequence[Dict[str, Any]], key: str, section: str) -> bool:
        vals = {s[section][key] for s in samples if key in s[section]}
        return len(vals) >= self.min_distinct

    def mine_input_envelope(
        self,
        fields: Sequence[FieldSpec],
        samples: Sequence[Dict[str, Dict[str, Any]]],
    ) -> InputEnvelope:
        """T12 (Input Envelope): Extracts observed numeric bounds and structural input caps."""
        ok_samples = [s for s in samples if s.get("status", "Ok") == "Ok"]
        bounds: Dict[str, Tuple[int, int]] = {}
        pairwise: List[Tuple[str, str]] = []
        in_by_dim: Dict[SemanticDim, List[str]] = {}
        for f in fields:
            if f.dim == SemanticDim.OPAQUE_ID or f.role not in ("in", "pre_state"):
                continue
            vals = [s["in"][f.name] for s in ok_samples if f.name in s["in"]]
            if vals:
                bounds[f.name] = (min(vals), max(vals))
                in_by_dim.setdefault(f.dim, []).append(f.name)
        for keys in in_by_dim.values():
            for a, b in combinations(keys, 2):
                if a.split("_")[0] == b.split("_")[0] or any(t in b for t in ("limit", "cap", "total", "len")):
                    if any(a not in s["in"] or b not in s["in"] for s in ok_samples):
                        continue
                    if all(s["in"][a] <= s["in"][b] for s in ok_samples):
                        pairwise.append((a, b))
                    elif all(s["in"][b] <= s["in"][a] for s in ok_samples):
                        pairwise.append((b, a))
        return InputEnvelope(bounds=bounds, pairwise_le=pairwise)

    def mine_postconditions(
        self,
        fields: Sequence[FieldSpec],
        samples: Sequence[Dict[str, Dict[str, Any]]],
    ) -> List[MinedInvariant]:
        """
        Each sample has shape: {"in": {...}, "out": {...}, "status": "Ok" | "Err"}.
        Returns pruned, dimensionally valid MinedInvariant list ready for Why3 emission.
        """
        fields = list(fields)
        samples = _annotate_replay_samples(fields, samples)
        ok_samples = [s for s in samples if s.get("status", "Ok") == "Ok"]
        if len(ok_samples) < self.min_support:
            return []

        in_by_dim: Dict[SemanticDim, List[str]] = {}
        out_by_dim: Dict[SemanticDim, List[str]] = {}
        for f in fields:
            if f.dim == SemanticDim.OPAQUE_ID:
                continue
            if f.role in ("in", "pre_state") and all(f.name in s["in"] for s in ok_samples):
                in_by_dim.setdefault(f.dim, []).append(f.name)
            elif f.role in ("out", "post_state") and all(f.name in s["out"] for s in ok_samples):
                out_by_dim.setdefault(f.dim, []).append(f.name)

        discovered: List[MinedInvariant] = []

        # ── Domain A & D: Money Ledger (T1 - T4) & Quota Ceiling (T11) ────────
        for dim in (SemanticDim.MONEY_AMOUNT, SemanticDim.QUOTA_COUNT):
            outs = [k for k in out_by_dim.get(dim, []) if self._has_entropy(ok_samples, k, "out")]
            ins = [k for k in in_by_dim.get(dim, []) if self._has_entropy(ok_samples, k, "in")]

            # T1: Output Partition Conservation (e.g., a_paid + b_paid == net_total)
            if len(outs) >= 3:
                for total_k in outs:
                    others = [k for k in outs if k != total_k]
                    for r in range(2, min(4, len(others) + 1)):
                        for parts in combinations(others, r):
                            if all(sum(s["out"][p] for p in parts) == s["out"][total_k] for s in ok_samples):
                                keel_lhs = " + ".join(f"res.{p}" for p in parts)
                                why_lhs = " + ".join(f"Int64.to_int result.{p}" for p in parts)
                                discovered.append(MinedInvariant(
                                    template_id="T1_PartitionConservation",
                                    domain="ledger",
                                    expl_tag=f"conservation_{'_'.join(parts)}_eq_{total_k}",
                                    keel_expr=f"{keel_lhs} == res.{total_k}",
                                    whyml_expr=f"{why_lhs} = Int64.to_int result.{total_k}",
                                    expr=["eq", _fold("add", [_out(p) for p in parts]), _out(total_k)],
                                    priority=100,
                                    check_fn=lambda inp, out, ps=parts, tk=total_k: sum(out[p] for p in ps) == out[tk],
                                ))

            # T11: Composite Quota Ceiling (reserved + committed <= limit)
            if dim == SemanticDim.QUOTA_COUNT and len(outs) >= 2:
                all_in_dim = in_by_dim.get(dim, [])
                cap_candidates = [k for k in all_in_dim + outs if any(t in k for t in ("limit", "cap"))]
                usage_outs = [k for k in outs if k not in cap_candidates]
                for cap_k in cap_candidates:
                    cap_sec = "out" if cap_k in outs else "in"
                    if len(usage_outs) >= 2:
                        for pair in combinations(usage_outs, 2):
                            if all(
                                s["out"][pair[0]] + s["out"][pair[1]] <= s[cap_sec][cap_k]
                                for s in ok_samples
                            ):
                                cap_keel = f"res.{cap_k}" if cap_sec == "out" else cap_k
                                cap_why = f"Int64.to_int result.{cap_k}" if cap_sec == "out" else f"Int64.to_int {cap_k}"
                                discovered.append(MinedInvariant(
                                    template_id="T11_QuotaCeiling",
                                    domain="quota",
                                    expl_tag=f"quota_cap_{pair[0]}_{pair[1]}",
                                    keel_expr=f"res.{pair[0]} + res.{pair[1]} <= {cap_keel}",
                                    whyml_expr=f"Int64.to_int result.{pair[0]} + Int64.to_int result.{pair[1]} <= {cap_why}",
                                    expr=["le", ["add", _out(pair[0]), _out(pair[1])],
                                          _out(cap_k) if cap_sec == "out" else _in(cap_k)],
                                    priority=96,
                                    check_fn=lambda inp, out, p=pair, ck=cap_k, cs=cap_sec: (
                                        out[p[0]] + out[p[1]] <= (out[ck] if cs == "out" else inp[ck])
                                    ),
                                ))

            # T2: Closed-System State Transfer Conservation (prev_a + prev_b == next_a + next_b)
            if len(ins) >= 2 and len(outs) >= 2:
                for in_pair in combinations(ins, 2):
                    for out_pair in combinations(outs, 2):
                        if all(
                            s["in"][in_pair[0]] + s["in"][in_pair[1]] == s["out"][out_pair[0]] + s["out"][out_pair[1]]
                            for s in ok_samples
                        ):
                            discovered.append(MinedInvariant(
                                template_id="T2_TransferConservation",
                                domain="ledger",
                                expl_tag=f"transfer_conservation_{'_'.join(out_pair)}",
                                keel_expr=f"res.{out_pair[0]} + res.{out_pair[1]} == {in_pair[0]} + {in_pair[1]}",
                                whyml_expr=(
                                    f"Int64.to_int result.{out_pair[0]} + Int64.to_int result.{out_pair[1]} = "
                                    f"Int64.to_int {in_pair[0]} + Int64.to_int {in_pair[1]}"
                                ),
                                expr=["eq", ["add", *map(_out, out_pair)], ["add", *map(_in, in_pair)]],
                                priority=95,
                                check_fn=lambda inp, out, ip=in_pair, op=out_pair: (
                                    inp[ip[0]] + inp[ip[1]] == out[op[0]] + out[op[1]]
                                ),
                            ))

            # T3: Non-Negativity of Money / Quota Outputs (out.f >= 0)
            for out_k in outs:
                if all(s["out"][out_k] >= 0 for s in ok_samples):
                    discovered.append(MinedInvariant(
                        template_id="T3_NonNegative",
                        domain="ledger" if dim == SemanticDim.MONEY_AMOUNT else "quota",
                        expl_tag=f"non_neg_{out_k}",
                        keel_expr=f"res.{out_k} >= 0",
                        whyml_expr=f"Int64.to_int result.{out_k} >= 0",
                        expr=["le", _integer(0), _out(out_k)],
                        priority=90,
                        check_fn=lambda inp, out, ok=out_k: out[ok] >= 0,
                    ))

            # T4: Same-Dimension Upper-Bound Dominance (out.part <= out.total, out.part <= in.orig)
            for a, b in combinations(outs, 2):
                if all(s["out"][a] == s["out"][b] for s in ok_samples):
                    continue
                if all(s["out"][a] <= s["out"][b] for s in ok_samples):
                    discovered.append(MinedInvariant(
                        template_id="T4_OutputDominance",
                        domain="ledger",
                        expl_tag=f"le_{a}_{b}",
                        keel_expr=f"res.{a} <= res.{b}",
                        whyml_expr=f"Int64.to_int result.{a} <= Int64.to_int result.{b}",
                        expr=["le", _out(a), _out(b)],
                        priority=80,
                        check_fn=lambda inp, out, ka=a, kb=b: out[ka] <= out[kb],
                    ))
                elif all(s["out"][b] <= s["out"][a] for s in ok_samples):
                    discovered.append(MinedInvariant(
                        template_id="T4_OutputDominance",
                        domain="ledger",
                        expl_tag=f"le_{b}_{a}",
                        keel_expr=f"res.{b} <= res.{a}",
                        whyml_expr=f"Int64.to_int result.{b} <= Int64.to_int result.{a}",
                        expr=["le", _out(b), _out(a)],
                        priority=80,
                        check_fn=lambda inp, out, ka=b, kb=a: out[ka] <= out[kb],
                    ))

            for out_k in outs:
                for in_k in ins:
                    out_prefix = out_k.split("_")[0]
                    in_prefix = in_k.split("_")[0]
                    if out_prefix != in_prefix and not any(t in in_k for t in ("limit", "cap", "total")):
                        continue
                    if all(s["out"][out_k] <= s["in"][in_k] for s in ok_samples):
                        discovered.append(MinedInvariant(
                            template_id="T4_InputCapBound",
                            domain="ledger" if dim == SemanticDim.MONEY_AMOUNT else "quota",
                            expl_tag=f"cap_{out_k}_by_{in_k}",
                            keel_expr=f"res.{out_k} <= {in_k}",
                            whyml_expr=f"Int64.to_int result.{out_k} <= Int64.to_int {in_k}",
                            expr=["le", _out(out_k), _in(in_k)],
                            priority=75,
                            check_fn=lambda inp, out, ok=out_k, ik=in_k: out[ok] <= inp[ik],
                        ))

        # ── Domain B: State Transition DAG, Err Rollback & Idempotency (T5-T7) ─
        state_ins = in_by_dim.get(SemanticDim.STATE_ENUM, [])
        state_outs = out_by_dim.get(SemanticDim.STATE_ENUM, [])
        if state_ins and state_outs:
            si, so = state_ins[0], state_outs[0]
            observed_edges = {(s["in"][si], s["out"][so]) for s in ok_samples if si in s["in"] and so in s["out"]}
            if len(observed_edges) >= 2 and _is_acyclic(observed_edges):
                edges_txt = ", ".join(f"{u}->{v}" for u, v in sorted(observed_edges))
                why_disj = " \\/ ".join(
                    f"(Int64.to_int {si} = {u} /\\ Int64.to_int result.{so} = {v})"
                    for u, v in sorted(observed_edges)
                )
                discovered.append(MinedInvariant(
                    template_id="T5_LegalStateDAG",
                    domain="state",
                    expl_tag="state_dag_whitelist",
                    keel_expr=f"({si}, res.{so}) in [{edges_txt}]",
                    whyml_expr=why_disj,
                    expr=_fold("or", [
                        ["and", ["eq", _in(si), _integer(u)], ["eq", _out(so), _integer(v)]]
                        for u, v in sorted(observed_edges)
                    ]),
                    priority=85,
                    check_fn=lambda inp, out, k_in=si, k_out=so, allowed=observed_edges: (
                        (inp[k_in], out[k_out]) in allowed
                    ),
                ))

        replay_source = _select_replay_source(fields, ok_samples)
        if replay_source is not None:
            replay_applicability, replay_guard_field, replay_key = replay_source

            def replay_applies(sample):
                return _is_live(sample.get("in", {}).get(replay_guard_field))

            replay_samples = [sample for sample in ok_samples if replay_applies(sample)]
            guard = _replay_condition(replay_guard_field)
            guard_keel = f"{replay_guard_field} != 0"
            guard_why = f"Int64.to_int {replay_guard_field} <> 0"

            in_dims = {
                f.name: f.dim for f in fields
                if f.role in ("in", "pre_state") and f.dim != SemanticDim.OPAQUE_ID
            }
            convergent_fields = list(dict.fromkeys(
                f.name for f in fields
                if f.role in ("out", "post_state")
                and f.name in in_dims
                and f.dim == in_dims[f.name]
                and f.dim != SemanticDim.OPAQUE_ID
            ))
            for name in convergent_fields:
                rows = [
                    (sample["in"][name], sample["out"][name])
                    for sample in replay_samples
                    if name in sample["in"] and name in sample["out"]
                ]
                if len(rows) != len(replay_samples) or not all(source == result for source, result in rows):
                    continue

                def check_replay(inp, out, field=name):
                    return not replay_applies({"in": inp}) or out[field] == inp[field]

                discovered.append(MinedInvariant(
                    template_id="T7_IdempotentReplay",
                    domain="state",
                    expl_tag=f"idempotent_replay_{name}",
                    keel_expr=f"{guard_keel} => res.{name} == {name}",
                    whyml_expr=(
                        f"{guard_why} -> "
                        f"Int64.to_int result.{name} = Int64.to_int {name}"
                    ),
                    expr=["implies", guard, ["eq", _out(name), _in(name)]],
                    priority=86,
                    check_fn=check_replay,
                    applies_fn=replay_applies,
                    replay_applicability=replay_applicability,
                    replay_key=replay_key,
                    replay_guard=guard,
                ))

        err_samples = [s for s in samples if s.get("status") == "Err"]
        if len(err_samples) >= 5:
            common_state_keys = [
                f.name for f in fields if f.role == "post_state" and f.dim != SemanticDim.OPAQUE_ID and any(
                    p.name == f.name and p.role == "pre_state" for p in fields
                )
            ]
            for sk in common_state_keys:
                if all(sk in s["out"] and sk in s["in"] and s["out"][sk] == s["in"][sk]
                       for s in err_samples):
                    discovered.append(MinedInvariant(
                        template_id="T6_ErrRollbackAtomicity",
                        domain="state",
                        expl_tag=f"err_rollback_{sk}",
                        keel_expr=f"res.is_err() => self.{sk} == old(self.{sk})",
                        whyml_expr=f"Int64.to_int self_out.{sk} = Int64.to_int self_in.{sk}",
                        expr=["eq", _out(sk), _in(sk)],
                        sample_status="Err",
                        priority=92,
                        check_fn=lambda inp, out, k=sk: out[k] == inp[k],
                    ))

        # ── Domain C: Slice/Collection Bounds & SlotMap Handles (T8 - T10) ────
        len_ins = [k for k in in_by_dim.get(SemanticDim.INDEX_LEN, []) if "len" in k]
        len_outs = [k for k in out_by_dim.get(SemanticDim.INDEX_LEN, []) if "len" in k]
        idx_outs = [k for k in out_by_dim.get(SemanticDim.INDEX_LEN, []) if "idx" in k or "offset" in k]
        for li in len_ins:
            for lo in len_outs:
                deltas = {s["out"][lo] - s["in"][li] for s in ok_samples}
                if deltas and deltas.issubset({-1, 0, 1}):
                    d_min, d_max = min(deltas), max(deltas)
                    discovered.append(MinedInvariant(
                        template_id="T8_LengthStepBound",
                        domain="collection",
                        expl_tag=f"len_step_{lo}",
                        keel_expr=f"{d_min} <= res.{lo} - {li} <= {d_max}",
                        whyml_expr=f"{d_min} <= Int64.to_int result.{lo} - Int64.to_int {li} <= {d_max}",
                        expr=["and", ["le", _integer(d_min), ["sub", _out(lo), _in(li)]],
                              ["le", ["sub", _out(lo), _in(li)], _integer(d_max)]],
                        priority=82,
                        check_fn=lambda inp, out, ki=li, ko=lo, lo_b=d_min, hi_b=d_max: (
                            lo_b <= out[ko] - inp[ki] <= hi_b
                        ),
                    ))
            for io in idx_outs:
                if all(0 <= s["out"][io] < s["in"][li] for s in ok_samples):
                    discovered.append(MinedInvariant(
                        template_id="T9_IndexSafetyMargin",
                        domain="collection",
                        expl_tag=f"index_safe_{io}",
                        keel_expr=f"0 <= res.{io} && res.{io} < {li}",
                        whyml_expr=f"0 <= Int64.to_int result.{io} < Int64.to_int {li}",
                        expr=["and", ["le", _integer(0), _out(io)], ["lt", _out(io), _in(li)]],
                        priority=88,
                        check_fn=lambda inp, out, ki=li, ko=io: 0 <= out[ko] < inp[ki],
                    ))

        hgen_ins = in_by_dim.get(SemanticDim.HANDLE_GEN, [])
        hgen_outs = out_by_dim.get(SemanticDim.HANDLE_GEN, [])
        occupancy_ins = [
            f.name for f in fields
            if f.role in ("in", "pre_state") and _is_occupancy_name(f.name)
        ]
        occupancy_outs = [
            f.name for f in fields
            if f.role in ("out", "post_state") and _is_occupancy_name(f.name)
        ]
        if len(hgen_ins) >= 2:
            ha, hb = hgen_ins[0], hgen_ins[1]
            occ = _select_occupancy((ha, hb), occupancy_ins)
            occ_section = "in"
            if occ is None:
                occ = _select_occupancy((ha, hb), occupancy_outs)
                occ_section = "out"
            eligible = [
                sample for sample in ok_samples
                if ha in sample["in"] and hb in sample["in"]
                and (occ is None or occ in sample[occ_section])
            ]
            live = [
                sample for sample in eligible
                if occ is None or _is_live(sample[occ_section][occ])
            ]

            def handle_gen_match(inp, out, left=ha, right=hb, occupancy=occ, section=occ_section):
                if occupancy is not None and _is_live((inp if section == "in" else out).get(occupancy)):
                    return inp[left] == inp[right]
                return occupancy is not None or inp[left] == inp[right]

            if live and all(sample["in"][ha] == sample["in"][hb] for sample in live):
                if occ is None:
                    keel_expr = f"{ha} == {hb}"
                    whyml_expr = f"Int64.to_int {ha} = Int64.to_int {hb}"
                    expr = ["eq", _in(ha), _in(hb)]
                else:
                    access = _in if occ_section == "in" else _out
                    prefix = "" if occ_section == "in" else "result."
                    keel_expr = f"{occ} == 0 || {ha} == {hb}" if occ_section == "in" else f"res.{occ} == 0 || {ha} == {hb}"
                    whyml_expr = (
                        f"Int64.to_int {prefix}{occ} = 0 \\/ "
                        f"Int64.to_int {ha} = Int64.to_int {hb}"
                    )
                    expr = ["or", ["eq", access(occ), _integer(0)], ["eq", _in(ha), _in(hb)]]
                discovered.append(MinedInvariant(
                    template_id="T10_HandleGenMatch",
                    domain="collection",
                    expl_tag=f"handle_gen_match_{ha}_{hb}" + (f"_when_{occ}" if occ else ""),
                    keel_expr=keel_expr,
                    whyml_expr=whyml_expr,
                    expr=expr,
                    priority=89,
                    check_fn=handle_gen_match,
                ))
        elif hgen_ins and hgen_outs:
            hi, ho = hgen_ins[0], hgen_outs[0]
            occ = _select_occupancy((ho,), occupancy_outs)
            occ_section = "out"
            if occ is None:
                occ = _select_occupancy((ho,), occupancy_ins)
                occ_section = "in"
            eligible = [
                sample for sample in ok_samples
                if hi in sample["in"] and ho in sample["out"]
                and (occ is None or occ in sample[occ_section])
            ]
            live = [
                sample for sample in eligible
                if occ is None or _is_live(sample[occ_section][occ])
            ]

            def handle_gen_monotonic(inp, out, source=hi, target=ho, occupancy=occ, section=occ_section):
                if occupancy is not None and _is_live((inp if section == "in" else out).get(occupancy)):
                    return out[target] >= inp[source]
                return occupancy is not None or out[target] >= inp[source]

            if live and all(sample["out"][ho] >= sample["in"][hi] for sample in live):
                if occ is None:
                    keel_expr = f"res.{ho} >= {hi}"
                    whyml_expr = f"Int64.to_int result.{ho} >= Int64.to_int {hi}"
                    expr = ["le", _in(hi), _out(ho)]
                else:
                    access = _in if occ_section == "in" else _out
                    prefix = "" if occ_section == "in" else "result."
                    keel_expr = (
                        f"{occ} == 0 || res.{ho} >= {hi}"
                        if occ_section == "in" else f"res.{occ} == 0 || res.{ho} >= {hi}"
                    )
                    whyml_expr = (
                        f"Int64.to_int {prefix}{occ} = 0 \\/ "
                        f"Int64.to_int result.{ho} >= Int64.to_int {hi}"
                    )
                    expr = ["or", ["eq", access(occ), _integer(0)], ["le", _in(hi), _out(ho)]]
                discovered.append(MinedInvariant(
                    template_id="T10_HandleGenMonotonic",
                    domain="collection",
                    expl_tag=f"handle_gen_mono_{ho}" + (f"_when_{occ}" if occ else ""),
                    keel_expr=keel_expr,
                    whyml_expr=whyml_expr,
                    expr=expr,
                    priority=87,
                    check_fn=handle_gen_monotonic,
                ))

        # ── Domain D: Version / Epoch Monotonicity (T12) ──────────────────────
        for vl_in in in_by_dim.get(SemanticDim.VERSION_EPOCH, []):
            for vl_out in out_by_dim.get(SemanticDim.VERSION_EPOCH, []):
                if all(s["out"][vl_out] >= s["in"][vl_in] for s in ok_samples):
                    discovered.append(MinedInvariant(
                        template_id="T12_MonotonicVersion",
                        domain="quota",
                        expl_tag=f"monotonic_{vl_out}",
                        keel_expr=f"res.{vl_out} >= {vl_in}",
                        whyml_expr=f"Int64.to_int result.{vl_out} >= Int64.to_int {vl_in}",
                        expr=["le", _in(vl_in), _out(vl_out)],
                        priority=70,
                        check_fn=lambda inp, out, ki=vl_in, ko=vl_out: out[ko] >= inp[ki],
                    ))

        # Gate 4: Subsumption & Top-K Cap
        discovered.sort(key=lambda inv: (-inv.priority, inv.expl_tag))
        deduped: List[MinedInvariant] = []
        seen_exprs: Set[str] = set()
        for inv in discovered:
            if inv.whyml_expr in seen_exprs:
                continue
            seen_exprs.add(inv.whyml_expr)
            deduped.append(inv)
        return deduped[:self.max_postconditions]


    def mine_candidates(self, fields, samples, *, build_id, event_ids, complete=True):
        """Emit trace-scoped VCV1 conjectures over the captured scalar samples."""
        fields = list(fields)
        event_ids = list(event_ids)
        if (not isinstance(build_id, str) or not build_id or type(complete) is not bool
                or len(event_ids) != len(samples)
                or any(not isinstance(ref, str) or not ref for ref in event_ids)
                or len(set(event_ids)) != len(event_ids)):
            raise ValueError("each sample needs a unique event ID and capture provenance")
        samples = [
            {
                "status": sample.get("status", "Ok"),
                **{
                    section: _normalize_candidate_scalars(sample.get(section, {}))
                    for section in ("in", "out")
                },
            }
            for sample in samples
        ]
        samples = _annotate_replay_samples(fields, samples)
        digest = _digest([build_id, complete, sorted(zip(event_ids, samples))])
        conjectures = [
            {
                "tag": inv.expl_tag,
                "status": inv.sample_status,
                "goal": inv.expr,
                "basis": inv.basis,
                "applies": inv.applies_fn,
                "replay_applicability": inv.replay_applicability,
                "replay_key": inv.replay_key,
                "replay_guard": inv.replay_guard,
            }
            for inv in self.mine_postconditions(fields, samples)
        ]
        envelope = self.mine_input_envelope(fields, samples)
        for name, (low, high) in sorted(envelope.bounds.items()):
            conjectures.append({
                "tag": f"observed_range_{name}",
                "status": "Ok",
                "goal": ["and", ["le", _integer(low), _in(name)],
                         ["le", _in(name), _integer(high)]],
                "basis": envelope.basis,
                "applies": None,
                "replay_applicability": None,
                "replay_key": None,
                "replay_guard": None,
            })
        for left, right in sorted(envelope.pairwise_le):
            conjectures.append({
                "tag": f"observed_le_{left}_{right}",
                "status": "Ok",
                "goal": ["le", _in(left), _in(right)],
                "basis": envelope.basis,
                "applies": None,
                "replay_applicability": None,
                "replay_key": None,
                "replay_guard": None,
            })

        candidates = {}
        for conjecture in conjectures:
            tag = conjecture["tag"]
            status = conjecture["status"]
            goal = conjecture["goal"]
            basis = conjecture["basis"]
            applies = conjecture["applies"]
            replay_applicability = conjecture["replay_applicability"]
            replay_key = conjecture["replay_key"]
            replay_guard = conjecture["replay_guard"]
            names = sorted(_variables(goal))
            rows = []
            refs = []
            for ref, sample in sorted(zip(event_ids, samples)):
                if sample["status"] != status:
                    continue
                if applies is not None and not applies(sample):
                    continue
                values = [sample[section].get(name) for section, name in
                          (symbol.split(".", 1) for symbol in names)]
                if all(value is not None for value in values):
                    rows.append(tuple(values))
                    refs.append(ref)
            if not rows:
                continue
            observed = _fold("or", [
                _fold("and", [["eq", ["v", "sample"], _integer(index)]] + [
                    ["eq", ["v", symbol], _integer(value)]
                    for symbol, value in zip(names, row)
                ])
                for index, row in enumerate(rows)
            ])
            vc_id = f"candidate:{tag}:{_digest([digest, status, goal])}"
            origin = {
                "build_id": build_id,
                "input_digest": digest,
                "event_ids": refs,
                "complete": complete,
                "basis": basis,
                "sample_status": status,
            }
            if replay_applicability is not None:
                origin["replay"] = {
                    "applicability": replay_applicability,
                    "key": replay_key,
                    "guard": deepcopy(replay_guard),
                    "event_ids": list(refs),
                }
            candidates[vc_id] = {
                "version": 1,
                "id": vc_id,
                "scope": "trace",
                "profile": "QF_LIA",
                "origin": origin,
                "symbols": dict.fromkeys([*names, "sample"], "Int"),
                "premises": [{"id": "captured_samples", "basis": basis,
                              "ref": f"capture:{digest}", "expr": observed}],
                "goal": goal,
                "bound": {"max_events": len(rows)},
            }
        return list(candidates.values())


def synthesize_keel_regression_test(
    fn_name: str,
    witness_inputs: Dict[str, int],
    broken_exprs: Sequence[str],
) -> str:
    """Generates a self-contained Keel regression unit test from a confirmed Replay counterexample."""
    args_str = ", ".join(f"{k}: {v}" for k, v in witness_inputs.items())
    call_args = ", ".join(str(value) for value in witness_inputs.values())
    assertions = "\n    ".join(f"assert({expr})" for expr in broken_exprs)
    return (
        f'test "hunt regression: {fn_name} ({args_str})" {{\n'
        f"    let res = {fn_name}({call_args})\n"
        f"    {assertions}\n"
        f"}}\n"
    )


def synthesize_channel_close_regression_test(
    send_event_id: Any,
    close_event_id: Optional[str] = None,
    *,
    witness_order: Optional[Sequence[str]] = None,
    payload: int = 42,
) -> str:
    """Emit a runnable Keel check in the selected channel witness order.

    ``send_event_id`` may be the witness record returned in ResultV1 evidence,
    an ordered sequence of witness events, or the legacy send event ID. When
    only legacy IDs are supplied, the modeled close-before-send order is used.
    """
    if isinstance(send_event_id, dict):
        events = send_event_id.get("events")
        if close_event_id is not None or not isinstance(events, list):
            raise ValueError("channel regression witness needs an event list")
        witness_order = [event.get("id") for event in events]
        send_ids = [event.get("id") for event in events if event.get("kind") == "channel_send"]
        close_ids = [event.get("id") for event in events if event.get("kind") == "channel_close"]
        if len(send_ids) != 1 or len(close_ids) != 1:
            raise ValueError("channel regression witness needs one send and one close")
        send_event_id, close_event_id = send_ids[0], close_ids[0]
    elif isinstance(send_event_id, (list, tuple)):
        if close_event_id is not None:
            raise ValueError("channel regression witness needs one event list")
        events = list(send_event_id)
        if all(isinstance(event, dict) for event in events):
            witness_order = [event.get("id") for event in events]
            send_ids = [event.get("id") for event in events if event.get("kind") == "channel_send"]
            close_ids = [event.get("id") for event in events if event.get("kind") == "channel_close"]
            if len(send_ids) != 1 or len(close_ids) != 1:
                raise ValueError("channel regression witness needs one send and one close")
            send_event_id, close_event_id = send_ids[0], close_ids[0]
        else:
            witness_order = [event for event in events if isinstance(event, str)]

    if (not isinstance(send_event_id, str) or not send_event_id
            or not isinstance(close_event_id, str) or not close_event_id
            or send_event_id == close_event_id):
        raise ValueError("channel regression needs distinct send and close event IDs")
    if type(payload) is not int or not -(2 ** 63) <= payload < 2 ** 63:
        raise ValueError("channel regression payload must be a signed 64-bit integer")

    if witness_order is None:
        witness_order = [close_event_id, send_event_id]
    if (not all(isinstance(event_id, str) for event_id in witness_order)
            or len(set(witness_order)) != len(witness_order)
            or {send_event_id, close_event_id} - set(witness_order)):
        raise ValueError("channel witness order must contain exactly one send and one close")

    def comment(value):
        return value.replace("\r", " ").replace("\n", " ")

    channel_order = [event_id for event_id in witness_order
                     if event_id in {send_event_id, close_event_id}]
    send_before_close = channel_order.index(send_event_id) < channel_order.index(close_event_id)
    expected_send = "Ok(_) => 1, Err(_) => 0" if send_before_close else "Err(SyncErr.Closed) => 1, _ => 0"
    operations = []
    for event_id in channel_order:
        if event_id == close_event_id:
            operations.append("    channel.close()")
        else:
            operations.extend([
                f"    let sent = channel.send({payload})",
                f"    assert_eq(match sent {{ {expected_send} }}, 1)",
            ])
    ordering = "send-before-close" if send_before_close else "close-before-send"
    return (
        "package rfc12.channel_close_regression\n\n"
        f"// witness: {' -> '.join(comment(event_id) for event_id in witness_order)}\n"
        "import std.sync.{Channel, SyncErr}\n\n"
        f'test "channel close witness preserves {ordering} ordering" {{\n'
        "    let channel = Channel.create(1)\n"
        "    defer channel.destroy()\n"
        + "\n".join(operations) + "\n"
        "}\n"
    )
