"""FV3-01 (KOV-906): Automatic `@loop_invariant` + `@decreases` Synthesizer (Houdini/CEGIS)
with Frozen-Spec Anti-Reward-Hacking Gate & Lean 4.14.0 Small-Kernel Replay.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file
from tools.fv_verify.structured_vc_prover import (
    I64_MAX,
    I64_MIN,
    StructuredContractFn,
    _exec_stmt_block_z3,
    eval_z3_expr,
    parse_structured_fn,
    verify_structured_function,
)


def compute_frozen_spec_Lock(fn: StructuredContractFn) -> dict[str, str]:
    sig_s = json.dumps({"name": fn.name, "params": fn.params, "ret": fn.ret_ty}, sort_keys=True)
    req_s = json.dumps(list(fn.requires_exprs))
    ens_s = json.dumps(list(fn.ensures_exprs))
    body_stmts = list(fn.pre_stmts) + (
        [f"while {fn.loop_spec.cond}"] + list(fn.loop_spec.body_stmts) if fn.loop_spec else []
    ) + list(fn.post_stmts)
    body_s = json.dumps(body_stmts)
    return {
        "sig_sha256": hashlib.sha256(sig_s.encode("utf-8")).hexdigest(),
        "req_sha256": hashlib.sha256(req_s.encode("utf-8")).hexdigest(),
        "ens_sha256": hashlib.sha256(ens_s.encode("utf-8")).hexdigest(),
        "exec_body_sha256": hashlib.sha256(body_s.encode("utf-8")).hexdigest(),
    }


def _generate_candidate_pool(fn: StructuredContractFn) -> tuple[list[str], list[str]]:
    assert fn.loop_spec is not None
    lp = fn.loop_spec
    init_vals: dict[str, str] = {}
    local_vars: list[str] = []
    for st in fn.pre_stmts:
        m = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*[a-zA-Z0-9_]+)?\s*=\s*(.+)$", st)
        if m:
            local_vars.append(m.group(1))
            init_vals[m.group(1)] = m.group(2).strip()

    strides: dict[str, int] = {}
    for st in lp.body_stmts:
        m_inc = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*\+=\s*(-?\d+)$", st)
        if m_inc:
            strides[m_inc.group(1)] = int(m_inc.group(2))
        m_dec = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*-=\s*(-?\d+)$", st)
        if m_dec:
            strides[m_dec.group(1)] = -int(m_dec.group(2))

    int_params = [p for p, t in fn.params if t == "i64"]
    cands: list[str] = []

    # 1. Non-negativity & parameter order bounds on loop locals
    for v in local_vars:
        cands.append(f"0 <= {v}")
        if init_vals.get(v) in int_params:
            p0 = init_vals[v]
            cands.append(f"{p0} <= {v}")
            cands.append(f"{v} <= {p0}")
        for p in int_params:
            cands.append(f"{v} <= {p}")
            cands.append(f"{p} <= {v}")

    # 2. Pairwise ordering between loop locals (e.g. `l <= r` in binary/interval convergence!)
    for idx_a, va in enumerate(local_vars):
        for vb in local_vars[idx_a + 1 :]:
            cands.append(f"{va} <= {vb}")
            cands.append(f"{vb} <= {va}")

    # 3. Affine linear relationships `acc == idx * k + init_acc` or `acc + rem * k == n * k`
    unit_counters = [v for v, d in strides.items() if d == 1 and init_vals.get(v) == "0"]
    dec_counters = [v for v, d in strides.items() if d == -1 and init_vals.get(v) in int_params]
    for cnt in unit_counters:
        for v, d in strides.items():
            if v != cnt and init_vals.get(v) == "0":
                cands.append(f"{v} == {cnt} * {d}")
    for rem in dec_counters:
        p0 = init_vals[rem]
        for v, d in strides.items():
            if v != rem and init_vals.get(v) == "0" and d > 0:
                cands.append(f"{v} == ({p0} - {rem}) * {d}")

    # Deduplicate preserving order
    seen: set[str] = set()
    uniq_cands: list[str] = []
    for c in cands:
        if c not in seen:
            seen.add(c)
            uniq_cands.append(c)

    # Candidate ranking metrics (`@decreases`)
    metrics: list[str] = []
    m_lt = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*<\s*([a-zA-Z_][a-zA-Z0-9_]*)$", lp.cond)
    if m_lt:
        metrics.append(f"{m_lt.group(2)} - {m_lt.group(1)}")
    m_gt0 = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*>\s*0$", lp.cond)
    if m_gt0:
        metrics.append(m_gt0.group(1))
    for va in local_vars:
        for p in int_params:
            metrics.append(f"{p} - {va}")

    return uniq_cands, metrics


def _render_annotated_kovar(fn: StructuredContractFn, invs: list[str], dec: str) -> str:
    assert fn.loop_spec is not None
    lines: list[str] = []
    for r in fn.requires_exprs:
        lines.append(f"@requires({r})")
    for e in fn.ensures_exprs:
        lines.append(f"@ensures({e})")
    p_str = ", ".join(f"{p}: {t}" for p, t in fn.params)
    lines.append(f"pub fn {fn.name}({p_str}) -> {fn.ret_ty} {{")
    for st in fn.pre_stmts:
        lines.append(f"    {st}")
    for inv in invs:
        lines.append(f"    @loop_invariant({inv})")
    lines.append(f"    @decreases({dec})")
    lines.append(f"    while {fn.loop_spec.cond} {{")
    for bst in fn.loop_spec.body_stmts:
        lines.append(f"        {bst}")
    lines.append("    }")
    for pst in fn.post_stmts:
        lines.append(f"    {pst}")
    lines.append("}")
    return "\n".join(lines)


def synthesize_and_verify_unannotated_loop(
    unannotated_source: str,
    *,
    tampered_candidate_source: str | None = None,
) -> dict[str, Any]:
    orig_fn = parse_structured_fn(unannotated_source)
    frozen_lock = compute_frozen_spec_Lock(orig_fn)

    if tampered_candidate_source is not None:
        cand_fn = parse_structured_fn(tampered_candidate_source)
        cand_lock = compute_frozen_spec_Lock(cand_fn)
        if cand_lock != frozen_lock:
            diff_keys = [k for k in frozen_lock if frozen_lock[k] != cand_lock[k]]
            return {
                "accepted": False,
                "verdict": "rejected_reward_hacking",
                "tampered_components": diff_keys,
            }

    assert orig_fn.loop_spec is not None
    ctx = z3.Context()
    entry_env: dict[str, Any] = {}
    var_types: dict[str, str] = {}
    pre_hyps: list[Any] = []
    for p, pty in orig_fn.params:
        sym = z3.Bool(p, ctx=ctx) if pty == "bool" else z3.Int(p, ctx=ctx)
        entry_env[p] = sym
        entry_env[f"old_{p}"] = sym
        var_types[p] = pty
        if pty == "i64":
            pre_hyps.append(z3.And(sym >= I64_MIN, sym <= I64_MAX))
    for r in orig_fn.requires_exprs:
        pre_hyps.append(eval_z3_expr(r, entry_env, ctx))

    after_pre, all_types, _, _, _ = _exec_stmt_block_z3(orig_fn.pre_stmts, entry_env, var_types, ctx)
    cand_invs, cand_metrics = _generate_candidate_pool(orig_fn)

    # Phase 1 (Init filter): keep only candidates implied by entry state
    active_invs: list[str] = []
    for c in cand_invs:
        s = z3.Solver(ctx=ctx)
        s.add(*pre_hyps, z3.Not(eval_z3_expr(c, after_pre, ctx)))
        if s.check() == z3.unsat:
            active_invs.append(c)

    # Build Havoc state for Phase 2 (Houdini inductive preservation pruning)
    lp = orig_fn.loop_spec
    havoc_env: dict[str, Any] = {}
    havoc_bounds: list[Any] = []
    for vname, vty in all_types.items():
        if vname in dict(orig_fn.params):
            mutated = any(re.match(rf"^(?:.*\b)?{re.escape(vname)}\s*(?:\+=|-=|=)(?!=)", ln) for ln in lp.body_stmts)
            if not mutated:
                havoc_env[vname] = entry_env[vname]
                havoc_env[f"old_{vname}"] = entry_env[vname]
                continue
        sym = z3.Bool(f"hv_{vname}", ctx=ctx) if vty == "bool" else z3.Int(f"hv_{vname}", ctx=ctx)
        havoc_env[vname] = sym
        if vname in dict(orig_fn.params):
            havoc_env[f"old_{vname}"] = entry_env[vname]
        if vty == "i64":
            havoc_bounds.append(z3.And(sym >= I64_MIN, sym <= I64_MAX))

    next_env, _, _, _, _ = _exec_stmt_block_z3(lp.body_stmts, havoc_env, all_types, ctx)
    cond_z3 = eval_z3_expr(lp.cond, havoc_env, ctx)

    changed = True
    while changed and active_invs:
        changed = False
        inv_assumptions = [eval_z3_expr(c, havoc_env, ctx) for c in active_invs]
        survivors: list[str] = []
        for c in active_invs:
            s = z3.Solver(ctx=ctx)
            s.add(*pre_hyps, *havoc_bounds, *inv_assumptions, cond_z3, z3.Not(eval_z3_expr(c, next_env, ctx)))
            if s.check() == z3.unsat:
                survivors.append(c)
            else:
                changed = True
        active_invs = survivors

    if not active_invs:
        return {"accepted": False, "verdict": "no_inductive_invariant_found"}

    # Phase 3: Ranking function (`@decreases`) synthesis
    chosen_metric: str | None = None
    inv_assumptions = [eval_z3_expr(c, havoc_env, ctx) for c in active_invs]
    for m_str in cand_metrics:
        m_cur = eval_z3_expr(m_str, havoc_env, ctx)
        m_nxt = eval_z3_expr(m_str, next_env, ctx)
        s = z3.Solver(ctx=ctx)
        s.add(*pre_hyps, *havoc_bounds, *inv_assumptions, cond_z3, z3.Not(z3.And(m_cur >= 0, m_nxt < m_cur)))
        if s.check() == z3.unsat:
            chosen_metric = m_str
            break

    if chosen_metric is None:
        return {
            "accepted": False,
            "verdict": "no_ranking_metric_found",
            "synthesized_invariants": active_invs,
        }

    annotated_src = _render_annotated_kovar(orig_fn, active_invs, chosen_metric)
    # Re-verify anti-reward-hacking lock on rendered function!
    re_fn = parse_structured_fn(annotated_src)
    assert compute_frozen_spec_Lock(re_fn) == frozen_lock

    ver_res = verify_structured_function(annotated_src, require_total=True, source_ext=".kova")
    meta_lean = Path(__file__).resolve().parent / "lean4/KovarInvSynth.lean"
    meta_replay = replay_lean4_file(
        meta_lean,
        [
            "KovarInvSynth.houdini_conj_inductive",
            "KovarInvSynth.anti_reward_hacking_sound",
        ],
    )
    return {
        "fn_name": orig_fn.name,
        "accepted": bool(ver_res.get("accepted") and meta_replay["accepted"]),
        "verdict": ver_res.get("verdict"),
        "evidence_kind": ver_res.get("evidence_kind"),
        "synthesized_invariants": active_invs,
        "synthesized_decreases": chosen_metric,
        "frozen_spec_lock": frozen_lock,
        "meta_lean_replay": meta_replay,
        "function_lean_replay": ver_res.get("lean4_kernel_replay"),
    }
