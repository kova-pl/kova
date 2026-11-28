#!/usr/bin/env python3
"""
Keel RFC-0012 Pillar 1: Dynamic Invariant Miner & Anti-Noise Rule Template Library.

Consumes lightweight runtime function entry/exit samples (collected via RFC-0006
`--probe` or `rt_obs_stub` Flight Recorder) and mines high-confidence, dimensionally
type-safe candidate contracts across all 4 backend domains (T1-T12) for Why3 `.mlcfg`
counterexample hunting.
"""

from __future__ import annotations
from dataclasses import dataclass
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


@dataclass(frozen=True)
class InputEnvelope:
    bounds: Dict[str, Tuple[int, int]]
    pairwise_le: List[Tuple[str, str]]


def infer_semantic_dim(name: str, explicit: Optional[SemanticDim] = None) -> SemanticDim:
    if explicit is not None:
        return explicit
    lower = name.lower()
    if lower.endswith(("_id", "_uid", "id")):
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
        for dim, keys in in_by_dim.items():
            for a, b in combinations(keys, 2):
                if a.split("_")[0] == b.split("_")[0] or any(t in b for t in ("limit", "cap", "total", "len")):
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
        ok_samples = [s for s in samples if s.get("status", "Ok") == "Ok"]
        if len(ok_samples) < self.min_support:
            return []

        in_by_dim: Dict[SemanticDim, List[str]] = {}
        out_by_dim: Dict[SemanticDim, List[str]] = {}
        for f in fields:
            if f.dim == SemanticDim.OPAQUE_ID:
                continue  # Gate 1: never synthesize arithmetic invariants on IDs
            if f.role in ("in", "pre_state"):
                in_by_dim.setdefault(f.dim, []).append(f.name)
            elif f.role in ("out", "post_state"):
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
                            priority=75,
                            check_fn=lambda inp, out, ok=out_k, ik=in_k: out[ok] <= inp[ik],
                        ))

        # ── Domain B: State Transition DAG, Err Rollback & Idempotency (T5-T7) ─
        state_ins = in_by_dim.get(SemanticDim.STATE_ENUM, [])
        state_outs = out_by_dim.get(SemanticDim.STATE_ENUM, [])
        if state_ins and state_outs:
            si, so = state_ins[0], state_outs[0]
            observed_edges = {(s["in"][si], s["out"][so]) for s in ok_samples if si in s["in"] and so in s["out"]}
            if len(observed_edges) >= 2:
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
                    priority=85,
                    check_fn=lambda inp, out, k_in=si, k_out=so, allowed=observed_edges: (
                        (inp[k_in], out[k_out]) in allowed
                    ),
                ))

        err_samples = [s for s in samples if s.get("status") == "Err"]
        if len(err_samples) >= 5:
            common_state_keys = [
                f.name for f in fields if f.role == "post_state" and any(
                    p.name == f.name and p.role == "pre_state" for p in fields
                )
            ]
            for sk in common_state_keys:
                if all(s["out"][sk] == s["in"][sk] for s in err_samples):
                    discovered.append(MinedInvariant(
                        template_id="T6_ErrRollbackAtomicity",
                        domain="state",
                        expl_tag=f"err_rollback_{sk}",
                        keel_expr=f"res.is_err() => self.{sk} == old(self.{sk})",
                        whyml_expr=f"Int64.to_int self_out.{sk} = Int64.to_int self_in.{sk}",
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
                        priority=88,
                        check_fn=lambda inp, out, ki=li, ko=io: 0 <= out[ko] < inp[ki],
                    ))

        hgen_ins = in_by_dim.get(SemanticDim.HANDLE_GEN, [])
        hgen_outs = out_by_dim.get(SemanticDim.HANDLE_GEN, [])
        if len(hgen_ins) >= 2:
            ha, hb = hgen_ins[0], hgen_ins[1]
            if all(s["in"][ha] == s["in"][hb] for s in ok_samples):
                discovered.append(MinedInvariant(
                    template_id="T10_HandleGenMatch",
                    domain="collection",
                    expl_tag=f"handle_gen_match_{ha}_{hb}",
                    keel_expr=f"{ha} == {hb}",
                    whyml_expr=f"Int64.to_int {ha} = Int64.to_int {hb}",
                    priority=89,
                    check_fn=lambda inp, out, a=ha, b=hb: inp[a] == inp[b],
                ))
        elif hgen_ins and hgen_outs:
            hi, ho = hgen_ins[0], hgen_outs[0]
            if all(s["out"][ho] >= s["in"][hi] for s in ok_samples):
                discovered.append(MinedInvariant(
                    template_id="T10_HandleGenMonotonic",
                    domain="collection",
                    expl_tag=f"handle_gen_mono_{ho}",
                    keel_expr=f"res.{ho} >= {hi}",
                    whyml_expr=f"Int64.to_int result.{ho} >= Int64.to_int {hi}",
                    priority=87,
                    check_fn=lambda inp, out, ki=hi, ko=ho: out[ko] >= inp[ki],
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


def synthesize_keel_regression_test(
    fn_name: str,
    witness_inputs: Dict[str, int],
    broken_exprs: Sequence[str],
) -> str:
    """Generates a self-contained Keel regression unit test from a confirmed Replay counterexample."""
    args_str = ", ".join(f"{k}: {v}" for k, v in witness_inputs.items())
    assertions = "\n    ".join(f"assert({expr})" for expr in broken_exprs)
    return (
        f'test "hunt regression: {fn_name} ({args_str})" {{\n'
        f"    let res = {fn_name}({args_str})\n"
        f"    {assertions}\n"
        f"}}\n"
    )
