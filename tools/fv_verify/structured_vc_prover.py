#!/usr/bin/env python3
"""FV2-01 (KOV-890): Structured `while` Loop Induction (`@loop_invariant` + `@decreases`)
Automatic Z3 Proof DAG + Lean 4.14.0 Small-Kernel Replay Prover (`.kova` & `.kova`).
"""

from __future__ import annotations

import ast
import hashlib
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.auto_vc_lean4 import _eval_expr as eval_machine_expr
from tools.fv_verify.lean4_replay_checker import replay_lean4_file

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class LoopBlockSpec:
    invariants: tuple[str, ...]
    decreases: str | None
    cond: str
    body_stmts: tuple[str, ...]


@dataclass(frozen=True)
class StructuredContractFn:
    name: str
    params: tuple[tuple[str, str], ...]
    ret_ty: str
    requires_exprs: tuple[str, ...]
    ensures_exprs: tuple[str, ...]
    pre_stmts: tuple[str, ...]
    loop_spec: LoopBlockSpec | None
    post_stmts: tuple[str, ...]


def _strip_comments(lines: list[str]) -> list[str]:
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("//"):
            continue
        if "//" in s:
            s = s.split("//", 1)[0].strip()
        if s:
            out.append(s)
    return out


def parse_structured_fn(source: str) -> StructuredContractFn:
    lines = _strip_comments(source.splitlines())
    reqs: list[str] = []
    enss: list[str] = []
    idx = 0
    while idx < len(lines) and lines[idx].startswith("@"):
        ln = lines[idx]
        if ln.startswith("@requires(") and ln.endswith(")"):
            reqs.append(ln[len("@requires(") : -1].strip())
        elif ln.startswith("@ensures(") and ln.endswith(")"):
            enss.append(ln[len("@ensures(") : -1].strip())
        else:
            raise ValueError(f"Unsupported function contract: {ln}")
        idx += 1

    if idx >= len(lines) or lines[-1] != "}" or not enss:
        raise ValueError("Expected one function with an ensures clause")
    header_m = re.match(
        r"^(?:pub\s+)?fn\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)\s*->\s*([a-zA-Z0-9_]+)\s*\{$",
        lines[idx],
    )
    if not header_m:
        raise ValueError(f"Unsupported function header: {lines[idx]}")
    name, raw_params, ret_ty = header_m.group(1), header_m.group(2).strip(), header_m.group(3)
    params: list[tuple[str, str]] = []
    if raw_params:
        for p in raw_params.split(","):
            pname, pty = [x.strip() for x in p.split(":")]
            params.append((pname, pty))

    names = [name for name, _ in params]
    if ret_ty != "i64" or any(ty not in ("i64", "bool") for _, ty in params):
        raise ValueError("Unsupported signature for structured replay")
    if len(set(names)) != len(names) or any(name == "result" or name.startswith("old_") for name in names):
        raise ValueError("Duplicate or reserved parameter name")
    body_lines = lines[idx + 1 : -1]
    pre_stmts: list[str] = []
    post_stmts: list[str] = []
    loop_invs: list[str] = []
    loop_dec: str | None = None
    loop_spec: LoopBlockSpec | None = None

    i = 0
    while i < len(body_lines):
        ln = body_lines[i]
        if ln.startswith("@loop_invariant(") and ln.endswith(")"):
            loop_invs.append(ln[len("@loop_invariant(") : -1].strip())
            i += 1
            continue
        if ln.startswith("@decreases(") and ln.endswith(")"):
            loop_dec = ln[len("@decreases(") : -1].strip()
            i += 1
            continue
        if ln.startswith("while ") and ln.endswith("{"):
            if loop_spec is not None:
                raise ValueError("Multiple top-level loops in one function not yet supported in FV2-01")
            cond = ln[len("while ") : -1].strip()
            depth = 1
            j = i + 1
            loop_body: list[str] = []
            while j < len(body_lines) and depth > 0:
                cur = body_lines[j]
                opens = cur.count("{")
                closes = cur.count("}")
                if depth == 1 and cur == "}":
                    depth = 0
                    j += 1
                    break
                depth += opens - closes
                loop_body.append(cur)
                j += 1
            if depth != 0:
                raise ValueError("Unterminated while block")
            loop_spec = LoopBlockSpec(
                invariants=tuple(loop_invs),
                decreases=loop_dec,
                cond=cond,
                body_stmts=tuple(loop_body),
            )
            i = j
            continue
        if loop_spec is None:
            pre_stmts.append(ln)
        else:
            post_stmts.append(ln)
        i += 1

    return StructuredContractFn(
        name=name,
        params=tuple(params),
        ret_ty=ret_ty,
        requires_exprs=tuple(reqs),
        ensures_exprs=tuple(enss),
        pre_stmts=tuple(pre_stmts),
        loop_spec=loop_spec,
        post_stmts=tuple(post_stmts),
    )


def _norm_expr_to_py(expr: str) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"old_\1", s)
    m = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", s)
    if m:
        return f"({_norm_expr_to_py(m.group(2))} if ({_norm_expr_to_py(m.group(1))}) else {_norm_expr_to_py(m.group(3))})"
    s = s.replace("&&", " and ").replace("||", " or ")
    s = re.sub(r"!(?!=)", " not ", s)
    s = re.sub(r"(?<![/])/(?![/])", "//", s)
    return s


def _ast_to_z3(node: ast.AST, env: dict[str, Any], ctx: z3.Context) -> Any:
    if isinstance(node, ast.Expression):
        return _ast_to_z3(node.body, env, ctx)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return z3.BoolVal(node.value, ctx=ctx)
        if isinstance(node.value, int):
            return z3.IntVal(node.value, ctx=ctx)
        raise ValueError(f"Unsupported constant: {node.value}")
    if isinstance(node, ast.Name):
        if node.id == "true":
            return z3.BoolVal(True, ctx=ctx)
        if node.id == "false":
            return z3.BoolVal(False, ctx=ctx)
        if node.id not in env:
            raise KeyError(f"Unbound identifier: {node.id}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        v = _ast_to_z3(node.operand, env, ctx)
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.Not):
            return z3.Not(v)
        raise ValueError(f"Unsupported unary op: {node.op}")
    if isinstance(node, ast.BinOp):
        l = _ast_to_z3(node.left, env, ctx)
        r = _ast_to_z3(node.right, env, ctx)
        if isinstance(node.op, ast.Add):
            return l + r
        if isinstance(node.op, ast.Sub):
            return l - r
        if isinstance(node.op, ast.Mult):
            return l * r
        if isinstance(node.op, ast.FloorDiv):
            return l / r
        if isinstance(node.op, ast.Mod):
            return l % r
        raise ValueError(f"Unsupported binary op: {node.op}")
    if isinstance(node, ast.BoolOp):
        vals = [_ast_to_z3(v, env, ctx) for v in node.values]
        return z3.And(*vals) if isinstance(node.op, ast.And) else z3.Or(*vals)
    if isinstance(node, ast.Compare):
        l = _ast_to_z3(node.left, env, ctx)
        r = _ast_to_z3(node.comparators[0], env, ctx)
        op = node.ops[0]
        if isinstance(op, ast.Eq):
            return l == r
        if isinstance(op, ast.NotEq):
            return l != r
        if isinstance(op, ast.Lt):
            return l < r
        if isinstance(op, ast.LtE):
            return l <= r
        if isinstance(op, ast.Gt):
            return l > r
        if isinstance(op, ast.GtE):
            return l >= r
        raise ValueError(f"Unsupported comparison: {op}")
    if isinstance(node, ast.IfExp):
        return z3.If(
            _ast_to_z3(node.test, env, ctx),
            _ast_to_z3(node.body, env, ctx),
            _ast_to_z3(node.orelse, env, ctx),
            ctx=ctx,
        )
    raise ValueError(f"Unsupported expression AST: {ast.dump(node)}")


def eval_z3_expr(expr: str, env: dict[str, Any], ctx: z3.Context) -> Any:
    return _ast_to_z3(ast.parse(_norm_expr_to_py(expr), mode="eval"), env, ctx)


def _desugar_assign_rhs(lhs: str, op: str, rhs: str) -> str:
    if op == "=":
        return rhs
    if op == "+=":
        return f"({lhs}) + ({rhs})"
    if op == "-=":
        return f"({lhs}) - ({rhs})"
    raise ValueError(f"Unsupported assignment operator: {op}")


def _exec_stmt_block_z3(
    stmts: tuple[str, ...] | list[str],
    env: dict[str, Any],
    var_types: dict[str, str],
    ctx: z3.Context,
) -> tuple[dict[str, Any], dict[str, str], list[Any], list[tuple[Any, Any]], Any]:
    cur_env = dict(env)
    cur_types = dict(var_types)
    traps: list[Any] = []
    early_rets: list[tuple[Any, Any]] = []
    broke = z3.BoolVal(False, ctx=ctx)

    i = 0
    while i < len(stmts):
        active = z3.Not(broke)
        for c_r, _ in early_rets:
            active = z3.And(active, z3.Not(c_r))

        ln = stmts[i]
        m_if_brk = re.match(r"^if\s+(.+?)\s*\{\s*break\s*\}$", ln)
        if m_if_brk:
            c = eval_machine_expr(m_if_brk.group(1), cur_env, ctx, traps, active)
            broke = z3.Or(broke, z3.And(active, c))
            i += 1
            continue

        m_if_ret = re.match(r"^if\s+(.+?)\s*\{\s*return\s+(.+?)\s*\}$", ln)
        if m_if_ret:
            c = eval_machine_expr(m_if_ret.group(1), cur_env, ctx, traps, active)
            cond_here = z3.And(active, c)
            v = eval_machine_expr(m_if_ret.group(2), cur_env, ctx, traps, cond_here)
            early_rets.append((cond_here, v))
            i += 1
            continue

        if ln.startswith("if ") and ln.endswith("{"):
            cond_str = ln[len("if ") : -1].strip()
            c = eval_machine_expr(cond_str, cur_env, ctx, traps, active)
            t_stmts: list[str] = []
            f_stmts: list[str] = []
            j = i + 1
            in_else = False
            depth = 1
            while j < len(stmts):
                cur = stmts[j]
                if depth == 1 and re.match(r"^\}\s*else\s*\{$", cur):
                    in_else = True
                    j += 1
                    continue
                if depth == 1 and cur == "}":
                    j += 1
                    break
                depth += cur.count("{") - cur.count("}")
                (f_stmts if in_else else t_stmts).append(cur)
                j += 1
            env_t, _, traps_t, rets_t, brk_t = _exec_stmt_block_z3(t_stmts, cur_env, cur_types, ctx)
            env_f, _, traps_f, rets_f, brk_f = _exec_stmt_block_z3(f_stmts, cur_env, cur_types, ctx)
            for k in cur_env:
                t_val = env_t.get(k, cur_env[k])
                f_val = env_f.get(k, cur_env[k])
                if not (t_val is f_val):
                    cur_env[k] = z3.If(z3.And(active, c), t_val, z3.If(active, f_val, cur_env[k], ctx=ctx), ctx=ctx)
            for tp in traps_t:
                traps.append(z3.And(active, c, tp))
            for tp in traps_f:
                traps.append(z3.And(active, z3.Not(c), tp))
            for cr, vr in rets_t:
                early_rets.append((z3.And(active, c, cr), vr))
            for cr, vr in rets_f:
                early_rets.append((z3.And(active, z3.Not(c), cr), vr))
            broke = z3.Or(broke, z3.And(active, z3.If(c, brk_t, brk_f, ctx=ctx)))
            i = j
            continue

        m_let = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*([a-zA-Z0-9_]+))?\s*=\s*(.+)$", ln)
        if m_let:
            vname, vty, rhs = m_let.group(1), m_let.group(2) or "i64", m_let.group(3)
            if vty not in ("i64", "bool") or vname in cur_env or vname.startswith("old_") or vname == "result":
                raise ValueError(f"Unsupported local binding: {ln}")
            val = eval_machine_expr(rhs, cur_env, ctx, traps, active)
            if z3.is_int(val) != (vty == "i64"):
                raise ValueError(f"Local value does not match its type: {ln}")
            cur_env[vname] = val
            cur_types[vname] = vty
            i += 1
            continue

        m_as = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(\+=|-=|=)\s*(.+)$", ln)
        if m_as:
            vname, op, rhs = m_as.group(1), m_as.group(2), m_as.group(3)
            full_rhs = _desugar_assign_rhs(vname, op, rhs)
            if vname not in cur_types or f"old_{vname}" in cur_env:
                raise ValueError(f"Unsupported assignment: {ln}")
            val = eval_machine_expr(full_rhs, cur_env, ctx, traps, active)
            prev = cur_env[vname]
            cur_env[vname] = z3.If(active, val, prev, ctx=ctx)
            i += 1
            continue

        m_ret = re.match(r"^return\s+(.+)$", ln)
        if m_ret:
            val = eval_machine_expr(m_ret.group(1), cur_env, ctx, traps, active)
            early_rets.append((active, val))
            i += 1
            break

        raise ValueError(f"Unsupported statement in structured prover: {ln}")

    return cur_env, cur_types, traps, early_rets, broke


def _check_vc_z3(ctx: z3.Context, hyps: list[Any], goal: Any, state_vars: dict[str, Any]) -> dict[str, Any]:
    s = z3.Solver(ctx=ctx)
    for h in hyps:
        s.add(h)
    s.add(z3.Not(goal))
    res = s.check()
    if res == z3.sat:
        m = s.model()
        cex: dict[str, Any] = {}
        for k, sym in state_vars.items():
            if k.startswith("old_"):
                continue
            ev = m.eval(sym, model_completion=True)
            cex[k] = bool(ev) if z3.is_bool(ev) else ev.as_long()
        return {"proved": False, "verdict": "refuted", "counterexample": cex}
    if res != z3.unsat:
        return {"proved": False, "verdict": "unknown"}
    prf_sexpr = s.proof().sexpr()
    return {
        "proved": True,
        "verdict": "proved",
        "z3_proof_sha256": hashlib.sha256(prf_sexpr.encode("utf-8")).hexdigest(),
        "z3_proof_bytes": len(prf_sexpr),
    }


def _to_lean_prop(expr: str, bool_vars: set[str]) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"old_\1", s)
    if s in bool_vars:
        return f"({s} = true)"
    if s.startswith("!") and s[1:].strip() in bool_vars:
        return f"({s[1:].strip()} = false)"
    s = s.replace("&&", " ∧ ").replace("||", " ∨ ").replace("==", " = ").replace("!=", " ≠ ")
    s = re.sub(r"!\s*\(([^)]+)\)", r"¬(\1)", s)
    return s


def _to_lean_term(expr: str, bool_vars: set[str]) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"old_\1", s)
    m = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", s)
    if m:
        return f"(if {_to_lean_prop(m.group(1), bool_vars)} then {_to_lean_term(m.group(2), bool_vars)} else {_to_lean_term(m.group(3), bool_vars)})"
    return s


def _extract_branch_assigns(stmts: list[str], bool_vars: set[str]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for ln in stmts:
        m_as = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(\+=|-=|=)\s*(.+)$", ln)
        if m_as:
            v = m_as.group(1)
            rhs = _desugar_assign_rhs(v, m_as.group(2), m_as.group(3))
            updates[v] = _to_lean_term(rhs, bool_vars)
    return updates


def _emit_lean_stmts(
    stmts: tuple[str, ...] | list[str],
    indent: str,
    split_conds: list[str],
    bool_vars: set[str],
) -> list[str]:
    lines: list[str] = []
    i = 0
    while i < len(stmts):
        ln = stmts[i]
        m_let = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*([a-zA-Z0-9_]+))?\s*=\s*(.+)$", ln)
        if m_let:
            ty_lean = "Bool" if (m_let.group(2) == "bool") else "Int"
            if m_let.group(2) == "bool":
                bool_vars.add(m_let.group(1))
            lines.append(f"{indent}let {m_let.group(1)} : {ty_lean} := {_to_lean_term(m_let.group(3), bool_vars)}")
            i += 1
            continue
        m_as = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(\+=|-=|=)\s*(.+)$", ln)
        if m_as:
            rhs = _desugar_assign_rhs(m_as.group(1), m_as.group(2), m_as.group(3))
            lines.append(f"{indent}let {m_as.group(1)} : Int := {_to_lean_term(rhs, bool_vars)}")
            i += 1
            continue
        if ln.startswith("if ") and ln.endswith("{"):
            cp = _to_lean_prop(ln[len("if ") : -1].strip(), bool_vars)
            split_conds.append(cp)
            t_stmts: list[str] = []
            f_stmts: list[str] = []
            j = i + 1
            in_else = False
            depth = 1
            while j < len(stmts):
                cur = stmts[j]
                if depth == 1 and re.match(r"^\}\s*else\s*\{$", cur):
                    in_else = True
                    j += 1
                    continue
                if depth == 1 and cur == "}":
                    j += 1
                    break
                depth += cur.count("{") - cur.count("}")
                (f_stmts if in_else else t_stmts).append(cur)
                j += 1
            upd_t = _extract_branch_assigns(t_stmts, bool_vars)
            upd_f = _extract_branch_assigns(f_stmts, bool_vars)
            touched = list(dict.fromkeys(list(upd_t.keys()) + list(upd_f.keys())))
            for v in touched:
                lines.append(f"{indent}let __prev_{v} : Int := {v}")
            for v in touched:
                vt = upd_t.get(v, f"__prev_{v}")
                vf = upd_f.get(v, f"__prev_{v}")
                lines.append(f"{indent}let {v} : Int := if {cp} then ({vt}) else ({vf})")
            i = j
            continue
        i += 1
    return lines


def synthesize_loop_lean4_theorems(
    fn: StructuredContractFn,
    loop_vars: list[tuple[str, str]],
) -> tuple[str, list[str]]:
    assert fn.loop_spec is not None
    lp = fn.loop_spec
    ns = f"KovarLoopVc_{fn.name}"
    bool_vars = {p for p, t in fn.params if t == "bool"}

    param_sig = " ".join(f"({p} : {'Bool' if t == 'bool' else 'Int'})" for p, t in fn.params)
    old_lets = [f"  let old_{p} := {p}" for p, _ in fn.params]
    param_bounds = [
        f"(h_{p}_b : {I64_MIN} ≤ {p} ∧ {p} ≤ {I64_MAX})"
        for p, t in fn.params
        if t == "i64"
    ]
    req_hyps = [f"(h_req_{i} : {_to_lean_prop(r, bool_vars)})" for i, r in enumerate(fn.requires_exprs)]
    inv_conj = " ∧ ".join(f"({_to_lean_prop(inv, bool_vars)})" for inv in lp.invariants)

    init_splits: list[str] = []
    pre_lets = _emit_lean_stmts(fn.pre_stmts, "  ", init_splits, set(bool_vars))
    init_tactics = ["  dsimp only"] + [f"  by_cases h_is_{k} : ({sc}) <;> simp_all" for k, sc in enumerate(init_splits)] + ["  all_goals omega"]

    all_state_vars: list[tuple[str, str]] = list(fn.params)
    seen = {p for p, _ in fn.params}
    for v, t in loop_vars:
        if v not in seen:
            all_state_vars.append((v, t))
            seen.add(v)
        if t == "bool":
            bool_vars.add(v)
    state_sig = " ".join(f"({v} : {'Bool' if t == 'bool' else 'Int'})" for v, t in all_state_vars)
    state_bounds = [
        f"(h_{v}_sb : {I64_MIN} ≤ {v} ∧ {v} ≤ {I64_MAX})"
        for v, t in all_state_vars
        if t == "i64"
    ]
    body_splits: list[str] = []
    body_lets = _emit_lean_stmts(lp.body_stmts, "  ", body_splits, set(bool_vars))
    pres_goal = f"({inv_conj})"
    if lp.decreases is not None:
        m_expr = _to_lean_term(lp.decreases, bool_vars)
        body_lets.insert(0, f"  let __m_prev : Int := {m_expr}")
        pres_goal = f"({inv_conj}) ∧ (0 ≤ __m_prev ∧ ({m_expr}) < __m_prev)"
    pres_tactics = ["  dsimp only"] + [f"  by_cases h_bs_{k} : ({sc}) <;> simp_all" for k, sc in enumerate(body_splits)] + ["  all_goals omega"]

    exit_splits: list[str] = []
    post_lets = _emit_lean_stmts(fn.post_stmts, "  ", exit_splits, set(bool_vars))
    ret_expr = "0"
    for ln in fn.post_stmts:
        if ln.startswith("return "):
            ret_expr = _to_lean_term(ln[len("return ") :], bool_vars)
    post_lets.append(f"  let result : Int := {ret_expr}")
    ens_conj = " ∧ ".join(f"({_to_lean_prop(e, bool_vars)})" for e in fn.ensures_exprs) if fn.ensures_exprs else "True"
    exit_tactics = ["  dsimp only"] + [f"  by_cases h_es_{k} : ({sc}) <;> simp_all" for k, sc in enumerate(exit_splits)] + ["  all_goals omega"]

    thms = [
        f"{ns}.vc_loop_init_{fn.name}",
        f"{ns}.vc_loop_step_{fn.name}",
        f"{ns}.vc_loop_exit_{fn.name}",
    ]
    src_lines = [
        f"namespace {ns}",
        "",
        f"theorem vc_loop_init_{fn.name} {param_sig} {' '.join(param_bounds + req_hyps)} :",
        *old_lets,
        *pre_lets,
        f"  {inv_conj} := by",
        *init_tactics,
        "",
        f"theorem vc_loop_step_{fn.name} {state_sig} {' '.join(state_bounds + req_hyps)}",
        f"    (h_inv : {inv_conj}) (h_cond : {_to_lean_prop(lp.cond, bool_vars)}) :",
        *old_lets,
        *body_lets,
        f"  {pres_goal} := by",
        *pres_tactics,
        "",
        f"theorem vc_loop_exit_{fn.name} {state_sig} {' '.join(state_bounds + req_hyps)}",
        f"    (h_inv : {inv_conj}) (h_not_cond : ¬({_to_lean_prop(lp.cond, bool_vars)})) :",
        *old_lets,
        *post_lets,
        f"  {ens_conj} := by",
        *exit_tactics,
        "",
        f"#print axioms vc_loop_init_{fn.name}",
        f"#print axioms vc_loop_step_{fn.name}",
        f"#print axioms vc_loop_exit_{fn.name}",
        "",
        f"end {ns}",
        "",
    ]
    return "\n".join(src_lines), thms


def verify_structured_function(
    source: str,
    *,
    require_total: bool = True,
    source_ext: str = ".kova",
) -> dict[str, Any]:
    if source_ext not in (".kova", ".kova"):
        return {"accepted": False, "verdict": "unsupported", "reason": f"unsupported_extension:{source_ext}"}

    try:
        return _verify_loop(source, require_total, source_ext)
    except (ValueError, KeyError, SyntaxError, z3.Z3Exception) as exc:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": str(exc)}


def _verify_loop(source: str, require_total: bool, source_ext: str) -> dict[str, Any]:
    fn = parse_structured_fn(source)
    ctx = z3.Context(proof=True)

    entry_env: dict[str, Any] = {}
    var_types: dict[str, str] = {}
    param_bounds: list[Any] = []
    for p, pty in fn.params:
        sym = z3.Bool(p, ctx=ctx) if pty == "bool" else z3.Int(p, ctx=ctx)
        entry_env[p] = sym
        entry_env[f"old_{p}"] = sym
        var_types[p] = pty
        if pty == "i64":
            param_bounds.append(z3.And(sym >= I64_MIN, sym <= I64_MAX))

    req_z3 = [eval_z3_expr(r, entry_env, ctx) for r in fn.requires_exprs]
    pre_hyps = param_bounds + req_z3

    s_vac = z3.Solver(ctx=ctx)
    for h in pre_hyps:
        s_vac.add(h)
    if s_vac.check() != z3.sat:
        return {"fn_name": fn.name, "accepted": False, "verdict": "infeasible_requires", "evidence_kind": "unsupported"}

    if fn.loop_spec is None:
        raise ValueError("Use verify_structured_function for loop functions (or delegate loop-free to auto_vc_lean4)")

    lp = fn.loop_spec
    if not lp.invariants:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": "refuted",
            "failed_obligation": "vc_loop_init",
            "reason": "missing_loop_invariant",
            "evidence_kind": "smt_verdict",
        }
    if require_total and lp.decreases is None:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": "unsupported",
            "failed_obligation": "vc_loop_decreases",
            "reason": "missing_decreases_for_total_correctness",
            "evidence_kind": "unsupported",
        }

    after_pre_env, all_var_types, pre_traps, pre_rets, _ = _exec_stmt_block_z3(
        fn.pre_stmts, entry_env, var_types, ctx
    )
    if pre_rets:
        raise ValueError("Early return before loop not supported in single-loop inductive form")

    inv_entry_z3 = [eval_z3_expr(inv, after_pre_env, ctx) for inv in lp.invariants]
    no_pre_trap = z3.Not(z3.Or(*pre_traps)) if pre_traps else z3.BoolVal(True, ctx=ctx)
    init_goal = z3.And(no_pre_trap, *inv_entry_z3)
    chk_init = _check_vc_z3(ctx, pre_hyps, init_goal, entry_env)
    if not chk_init["proved"]:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": chk_init["verdict"],
            "failed_obligation": "vc_loop_init",
            "counterexample": chk_init.get("counterexample"),
            "evidence_kind": "smt_verdict",
        }

    havoc_env: dict[str, Any] = {}
    havoc_bounds: list[Any] = []
    loop_vars_ordered: list[tuple[str, str]] = []
    for vname, vty in all_var_types.items():
        if vname in dict(fn.params):
            mutated = any(re.match(rf"^(?:.*\b)?{re.escape(vname)}\s*(?:\+=|-=|=)(?!=)", ln) for ln in lp.body_stmts)
            if not mutated:
                havoc_env[vname] = entry_env[vname]
                havoc_env[f"old_{vname}"] = entry_env[vname]
                continue
        sym = z3.Bool(f"loop_{vname}", ctx=ctx) if vty == "bool" else z3.Int(f"loop_{vname}", ctx=ctx)
        havoc_env[vname] = sym
        if vname in dict(fn.params):
            havoc_env[f"old_{vname}"] = entry_env[vname]
        loop_vars_ordered.append((vname, vty))
        if vty == "i64":
            havoc_bounds.append(z3.And(sym >= I64_MIN, sym <= I64_MAX))

    inv_cur_z3 = [eval_z3_expr(inv, havoc_env, ctx) for inv in lp.invariants]
    guard_traps: list[Any] = []
    cond_cur_z3 = eval_machine_expr(lp.cond, havoc_env, ctx, guard_traps, z3.BoolVal(True, ctx=ctx))
    head_hyps = pre_hyps + havoc_bounds + inv_cur_z3
    if guard_traps:
        guard_check = _check_vc_z3(ctx, head_hyps, z3.Not(z3.Or(*guard_traps)), havoc_env)
        if not guard_check["proved"]:
            return {
                "accepted": False, "verdict": guard_check["verdict"],
                "failed_obligation": "vc_loop_guard_no_trap",
                "counterexample": guard_check.get("counterexample"), "evidence_kind": "smt_verdict",
            }
    step_hyps = head_hyps + [cond_cur_z3]

    next_env, _, body_traps, body_rets, body_broke = _exec_stmt_block_z3(
        lp.body_stmts, havoc_env, all_var_types, ctx
    )

    no_body_trap = z3.Not(z3.Or(*body_traps)) if body_traps else z3.BoolVal(True, ctx=ctx)
    chk_trap = _check_vc_z3(ctx, step_hyps, no_body_trap, havoc_env)
    if not chk_trap["proved"]:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": chk_trap["verdict"],
            "failed_obligation": "vc_loop_body_no_trap",
            "counterexample": chk_trap.get("counterexample"),
            "evidence_kind": "smt_verdict",
        }

    if not z3.is_false(z3.simplify(body_broke)):
        return {
            "accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported",
            "reason": "break_exit_not_modeled",
        }

    early_ret_any = z3.Or(*(c for c, _ in body_rets)) if body_rets else z3.BoolVal(False, ctx=ctx)
    continues = z3.And(z3.Not(body_broke), z3.Not(early_ret_any))
    inv_next_z3 = [eval_z3_expr(inv, next_env, ctx) for inv in lp.invariants]
    chk_pres = _check_vc_z3(ctx, step_hyps + [continues], z3.And(*inv_next_z3), havoc_env)
    if not chk_pres["proved"]:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": chk_pres["verdict"],
            "failed_obligation": "vc_loop_preserve",
            "counterexample": chk_pres.get("counterexample"),
            "evidence_kind": "smt_verdict",
        }

    dec_audit: dict[str, Any] | None = None
    if lp.decreases is not None:
        m_cur = eval_z3_expr(lp.decreases, havoc_env, ctx)
        m_next = eval_z3_expr(lp.decreases, next_env, ctx)
        chk_nonneg = _check_vc_z3(ctx, step_hyps + [continues], m_cur >= 0, havoc_env)
        if not chk_nonneg["proved"]:
            return {
                "fn_name": fn.name,
                "accepted": False,
                "verdict": chk_nonneg["verdict"],
                "failed_obligation": "vc_loop_decreases_nonneg",
                "counterexample": chk_nonneg.get("counterexample"),
                "evidence_kind": "smt_verdict",
            }
        chk_dec = _check_vc_z3(ctx, step_hyps + [continues], m_next < m_cur, havoc_env)
        if not chk_dec["proved"]:
            return {
                "fn_name": fn.name,
                "accepted": False,
                "verdict": chk_dec["verdict"],
                "failed_obligation": "vc_loop_decreases_strict",
                "counterexample": chk_dec.get("counterexample"),
                "evidence_kind": "smt_verdict",
            }
        dec_audit = {
            "nonneg_proof_sha256": chk_nonneg["z3_proof_sha256"],
            "strict_dec_proof_sha256": chk_dec["z3_proof_sha256"],
        }

    exit_hyps = pre_hyps + havoc_bounds + inv_cur_z3 + [z3.Not(cond_cur_z3)]
    post_env, _, post_traps, post_rets, _ = _exec_stmt_block_z3(
        fn.post_stmts, havoc_env, all_var_types, ctx
    )
    if not post_rets:
        raise ValueError("Function must return after while loop")
    ret_val = post_rets[-1][1]
    for cr, vr in reversed(post_rets[:-1]):
        ret_val = z3.If(cr, vr, ret_val, ctx=ctx)
    ens_env = dict(post_env)
    ens_env["result"] = ret_val
    no_post_trap = z3.Not(z3.Or(*post_traps)) if post_traps else z3.BoolVal(True, ctx=ctx)
    ens_z3 = [eval_z3_expr(e, ens_env, ctx) for e in fn.ensures_exprs]
    returns = z3.Or(*(cond for cond, _ in post_rets))
    chk_exit = _check_vc_z3(ctx, exit_hyps, z3.And(returns, no_post_trap, *ens_z3), havoc_env)
    if not chk_exit["proved"]:
        return {
            "fn_name": fn.name,
            "accepted": False,
            "verdict": chk_exit["verdict"],
            "failed_obligation": "vc_loop_exit",
            "counterexample": chk_exit.get("counterexample"),
            "evidence_kind": "smt_verdict",
        }

    for cr, vr in body_rets:
        er_env = dict(next_env)
        er_env["result"] = vr
        er_ens = [eval_z3_expr(e, er_env, ctx) for e in fn.ensures_exprs]
        chk_er = _check_vc_z3(ctx, step_hyps + [cr], z3.And(*er_ens), havoc_env)
        if not chk_er["proved"]:
            return {
                "fn_name": fn.name,
                "accepted": False,
                "verdict": chk_er["verdict"],
                "failed_obligation": "vc_loop_early_return_exit",
                "counterexample": chk_er.get("counterexample"),
                "evidence_kind": "smt_verdict",
            }

    lean_res: dict[str, Any]
    if not body_rets and z3.is_false(z3.simplify(body_broke)):
        lean_src, thm_names = synthesize_loop_lean4_theorems(fn, loop_vars_ordered)
        with tempfile.NamedTemporaryFile("w", suffix=".lean", delete=False, encoding="utf-8") as tmp:
            tmp.write(lean_src)
            tmp_path = Path(tmp.name)
        try:
            lean_res = replay_lean4_file(tmp_path, thm_names)
        finally:
            tmp_path.unlink(missing_ok=True)
    else:
        lean_res = {"accepted": False, "evidence_kind": "smt_verdict", "reason": "early_exit_z3_proved"}

    ev_kind = "kernel_checked" if lean_res.get("accepted") else "smt_verdict"
    return {
        "fn_name": fn.name,
        "source_ext": source_ext,
        "accepted": True,
        "verdict": "proved",
        "correctness_strength": "total" if lp.decreases is not None else "partial",
        "evidence_kind": ev_kind,
        "machine_safety_evidence_kind": "smt_verdict",
        "z3_obligations": {
            "vc_loop_init": chk_init["z3_proof_sha256"],
            "vc_loop_body_no_trap": chk_trap["z3_proof_sha256"],
            "vc_loop_preserve": chk_pres["z3_proof_sha256"],
            "vc_loop_decreases": dec_audit,
            "vc_loop_exit": chk_exit["z3_proof_sha256"],
        },
        "lean4_kernel_replay": lean_res,
    }
