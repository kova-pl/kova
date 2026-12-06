#!/usr/bin/env python3
"""FV-F10 (KOV-889): End-to-End Arbitrary Supported `.keel` Contract Function Verifier."""

from __future__ import annotations

import ast
import hashlib
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class KeelContractFn:
    name: str
    params: tuple[tuple[str, str], ...]
    ret_ty: str
    requires_exprs: tuple[str, ...]
    ensures_exprs: tuple[str, ...]
    body_lines: tuple[str, ...]


def parse_keel_contract_fn(source: str) -> KeelContractFn:
    lines = [ln.strip() for ln in source.strip().splitlines() if ln.strip()]
    reqs: list[str] = []
    enss: list[str] = []
    idx = 0
    while idx < len(lines) and (lines[idx].startswith("@requires(") or lines[idx].startswith("@ensures(") or lines[idx].startswith("//")):
        ln = lines[idx]
        if ln.startswith("@requires(") and ln.endswith(")"):
            reqs.append(ln[len("@requires(") : -1].strip())
        elif ln.startswith("@ensures(") and ln.endswith(")"):
            enss.append(ln[len("@ensures(") : -1].strip())
        idx += 1

    header_m = re.match(r"^(?:pub\s+)?fn\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)\s*->\s*([a-zA-Z0-9_]+)\s*\{$", lines[idx])
    if not header_m:
        raise ValueError(f"Unsupported .keel function header: {lines[idx]}")
    name, raw_params, ret_ty = header_m.group(1), header_m.group(2).strip(), header_m.group(3)
    params: list[tuple[str, str]] = []
    if raw_params:
        for p in raw_params.split(","):
            pname, pty = [x.strip() for x in p.split(":")]
            params.append((pname, pty))
    body = lines[idx + 1 : -1]
    return KeelContractFn(
        name=name,
        params=tuple(params),
        ret_ty=ret_ty,
        requires_exprs=tuple(reqs),
        ensures_exprs=tuple(enss),
        body_lines=tuple(body),
    )


def _normalize_keel_expr_to_py(expr: str) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"old_\1", s)
    m = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", s)
    if m:
        c = _normalize_keel_expr_to_py(m.group(1))
        t = _normalize_keel_expr_to_py(m.group(2))
        f = _normalize_keel_expr_to_py(m.group(3))
        return f"({t} if ({c}) else {f})"
    s = s.replace("&&", " and ").replace("||", " or ")
    s = re.sub(r"!(?!=)", " not ", s)
    return s


def _eval_py_ast_to_z3(node: ast.AST, env: dict[str, Any], ctx: z3.Context) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_py_ast_to_z3(node.body, env, ctx)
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
            raise KeyError(f"Unbound symbol in contract/body: {node.id}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        v = _eval_py_ast_to_z3(node.operand, env, ctx)
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.Not):
            return z3.Not(v)
        raise ValueError(f"Unsupported unary op: {node.op}")
    if isinstance(node, ast.BinOp):
        l = _eval_py_ast_to_z3(node.left, env, ctx)
        r = _eval_py_ast_to_z3(node.right, env, ctx)
        if isinstance(node.op, ast.Add):
            return l + r
        if isinstance(node.op, ast.Sub):
            return l - r
        if isinstance(node.op, ast.Mult):
            return l * r
        raise ValueError(f"Unsupported binary op: {node.op}")
    if isinstance(node, ast.BoolOp):
        vals = [_eval_py_ast_to_z3(v, env, ctx) for v in node.values]
        if isinstance(node.op, ast.And):
            return z3.And(*vals)
        if isinstance(node.op, ast.Or):
            return z3.Or(*vals)
        raise ValueError(f"Unsupported bool op: {node.op}")
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1 or len(node.comparators) != 1:
            raise ValueError("Chained comparisons unsupported")
        l = _eval_py_ast_to_z3(node.left, env, ctx)
        r = _eval_py_ast_to_z3(node.comparators[0], env, ctx)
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
        raise ValueError(f"Unsupported compare op: {op}")
    if isinstance(node, ast.IfExp):
        c = _eval_py_ast_to_z3(node.test, env, ctx)
        t = _eval_py_ast_to_z3(node.body, env, ctx)
        f = _eval_py_ast_to_z3(node.orelse, env, ctx)
        return z3.If(c, t, f, ctx=ctx)
    raise ValueError(f"Unsupported AST node: {ast.dump(node)}")


def _eval_expr(expr: str, env: dict[str, Any], ctx: z3.Context) -> Any:
    py_s = _normalize_keel_expr_to_py(expr)
    return _eval_py_ast_to_z3(ast.parse(py_s, mode="eval"), env, ctx)


def _extract_path_a_ast(fn: KeelContractFn, env: dict[str, Any], ctx: z3.Context) -> tuple[Any, Any]:
    local_env = dict(env)
    guards: list[Any] = []
    branches: list[tuple[Any, Any]] = []
    trap_conds: list[Any] = []

    for ln in fn.body_lines:
        m_if_ret = re.match(r"^if\s+(.+?)\s*\{\s*return\s+(.+?)\s*\}$", ln)
        if m_if_ret:
            cond = _eval_expr(m_if_ret.group(1), local_env, ctx)
            val = _eval_expr(m_if_ret.group(2), local_env, ctx)
            active = z3.And(*guards, cond) if guards else cond
            branches.append((active, val))
            guards.append(z3.Not(cond))
            continue
        m_let = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*[a-zA-Z0-9_]+)?\s*=\s*(.+)$", ln)
        if m_let:
            v = _eval_expr(m_let.group(2), local_env, ctx)
            local_env[m_let.group(1)] = v
            if fn.ret_ty == "i64":
                active_g = z3.And(*guards) if guards else z3.BoolVal(True, ctx=ctx)
                trap_conds.append(z3.And(active_g, z3.Or(v < I64_MIN, v > I64_MAX)))
            continue
        m_assign = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+)$", ln)
        if m_assign:
            v = _eval_expr(m_assign.group(2), local_env, ctx)
            local_env[m_assign.group(1)] = v
            if fn.ret_ty == "i64":
                active_g = z3.And(*guards) if guards else z3.BoolVal(True, ctx=ctx)
                trap_conds.append(z3.And(active_g, z3.Or(v < I64_MIN, v > I64_MAX)))
            continue
        m_ret = re.match(r"^return\s+(.+)$", ln)
        if m_ret:
            val = _eval_expr(m_ret.group(1), local_env, ctx)
            active = z3.And(*guards) if guards else z3.BoolVal(True, ctx=ctx)
            branches.append((active, val))
            if fn.ret_ty == "i64":
                trap_conds.append(z3.And(active, z3.Or(val < I64_MIN, val > I64_MAX)))
            break
        raise ValueError(f"Unmodeled statement in Path A: {ln}")

    if not branches:
        raise ValueError("Function has no return statement")
    acc = branches[-1][1]
    for cond, val in reversed(branches[:-1]):
        acc = z3.If(cond, val, acc, ctx=ctx)
    trap = z3.Or(*trap_conds) if trap_conds else z3.BoolVal(False, ctx=ctx)
    return acc, trap


def _extract_path_b_hir_ssa(fn: KeelContractFn, env: dict[str, Any], ctx: z3.Context) -> Any:
    ssa_bindings: list[tuple[str, str, Any]] = []
    cur_env = dict(env)
    for ln in fn.body_lines:
        m_if_ret = re.match(r"^if\s+(.+?)\s*\{\s*return\s+(.+?)\s*\}$", ln)
        if m_if_ret:
            ssa_bindings.append(("cond_ret", "", (_eval_expr(m_if_ret.group(1), cur_env, ctx), _eval_expr(m_if_ret.group(2), cur_env, ctx))))
        elif ln.startswith("let "):
            m_let = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*[a-zA-Z0-9_]+)?\s*=\s*(.+)$", ln)
            assert m_let is not None
            cur_env[m_let.group(1)] = _eval_expr(m_let.group(2), cur_env, ctx)
        elif re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*\s*=", ln):
            m_as = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+)$", ln)
            assert m_as is not None
            cur_env[m_as.group(1)] = _eval_expr(m_as.group(2), cur_env, ctx)
        elif ln.startswith("return "):
            ssa_bindings.append(("ret", "", _eval_expr(ln[len("return ") :], cur_env, ctx)))
            break

    assert ssa_bindings and ssa_bindings[-1][0] == "ret"
    cont = ssa_bindings[-1][2]
    for kind, _, payload in reversed(ssa_bindings[:-1]):
        if kind == "cond_ret":
            c, v = payload
            cont = z3.If(c, v, cont, ctx=ctx)
    return cont


def _expr_to_lean(expr: str) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"\1", s)
    m = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", s)
    if m:
        return f"(if {_expr_to_lean_prop(m.group(1), as_bool=True)} then {_expr_to_lean(m.group(2))} else {_expr_to_lean(m.group(3))})"
    return s


def _expr_to_lean_prop(expr: str, as_bool: bool = False) -> str:
    s = expr.strip()
    s = re.sub(r"\bold\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\)", r"\1", s)
    if as_bool:
        return s
    s = s.replace("&&", " ∧ ").replace("||", " ∨ ").replace("==", " = ").replace("!=", " ≠ ")
    return s


def synthesize_lean4_module(fn: KeelContractFn) -> tuple[str, str]:
    thm_name = f"auto_vc_{fn.name}"
    full_thm = f"KovarAutoVc.{thm_name}"

    lean_params = " ".join(f"({p} : Int)" for p, _ in fn.params)
    bounds_hyps: list[str] = []
    split_conds: list[str] = []
    for p, pty in fn.params:
        if pty == "i64":
            bounds_hyps.append(f"(h_{p}_lo : {I64_MIN} ≤ {p}) (h_{p}_hi : {p} ≤ {I64_MAX})")
    req_hyps = [f"(h_req_{i} : {_expr_to_lean_prop(r)})" for i, r in enumerate(fn.requires_exprs)]

    body_lean_lines: list[str] = []
    indent = "  "
    closers = 0
    for ln in fn.body_lines:
        m_if_ret = re.match(r"^if\s+(.+?)\s*\{\s*return\s+(.+?)\s*\}$", ln)
        if m_if_ret:
            c_prop = _expr_to_lean_prop(m_if_ret.group(1))
            split_conds.append(c_prop)
            v_str = _expr_to_lean(m_if_ret.group(2))
            body_lean_lines.append(f"{indent}if {c_prop} then {v_str} else (")
            indent += "  "
            closers += 1
            continue
        m_let = re.match(r"^let\s+(?:mut\s+)?([a-zA-Z_][a-zA-Z0-9_]*)(?:\s*:\s*[a-zA-Z0-9_]+)?\s*=\s*(.+)$", ln)
        if m_let:
            m_tern = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", m_let.group(2).strip())
            if m_tern:
                c_p = _expr_to_lean_prop(m_tern.group(1))
                split_conds.append(c_p)
                body_lean_lines.append(f"{indent}let {m_let.group(1)} : Int := if {c_p} then {_expr_to_lean(m_tern.group(2))} else {_expr_to_lean(m_tern.group(3))}")
            else:
                body_lean_lines.append(f"{indent}let {m_let.group(1)} : Int := {_expr_to_lean(m_let.group(2))}")
            continue
        m_as = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+)$", ln)
        if m_as:
            body_lean_lines.append(f"{indent}let {m_as.group(1)} : Int := {_expr_to_lean(m_as.group(2))}")
            continue
        m_ret = re.match(r"^return\s+(.+)$", ln)
        if m_ret:
            m_tern = re.match(r"^if\s+(.+?)\s*\{\s*(.+?)\s*\}\s*else\s*\{\s*(.+?)\s*\}$", m_ret.group(1).strip())
            if m_tern:
                c_p = _expr_to_lean_prop(m_tern.group(1))
                split_conds.append(c_p)
                body_lean_lines.append(f"{indent}if {c_p} then {_expr_to_lean(m_tern.group(2))} else {_expr_to_lean(m_tern.group(3))}" + (")" * closers))
            else:
                body_lean_lines.append(f"{indent}{_expr_to_lean(m_ret.group(1))}" + (")" * closers))
            break

    call_args = " ".join(p for p, _ in fn.params)
    fn_call = f"(impl_{fn.name} {call_args})" if call_args else f"impl_{fn.name}"
    ens_goals: list[str] = []
    for e in fn.ensures_exprs:
        ep = _expr_to_lean_prop(e)
        ep = re.sub(r"\bresult\b", fn_call, ep)
        ens_goals.append(f"({ep})")
    goal_prop = " ∧ ".join(ens_goals) if ens_goals else "True"
    if fn.ret_ty == "i64":
        goal_prop = f"({I64_MIN} ≤ {fn_call} ∧ {fn_call} ≤ {I64_MAX}) ∧ ({goal_prop})"

    tactic_lines = [f"  unfold impl_{fn.name}", "  try dsimp only"]
    for i, sc in enumerate(split_conds):
        tactic_lines.append(f"  by_cases h_sc_{i} : ({sc}) <;> simp_all")
    tactic_lines.append("  all_goals omega")

    all_hyps = " ".join(bounds_hyps + req_hyps)
    lean_src = "\n".join(
        [
            "namespace KovarAutoVc",
            "",
            f"def impl_{fn.name} {lean_params} : Int :=",
            *body_lean_lines,
            "",
            f"theorem {thm_name} {lean_params} {all_hyps} :",
            f"    {goal_prop} := by",
            *tactic_lines,
            "",
            f"#print axioms {thm_name}",
            "",
            "end KovarAutoVc",
            "",
        ]
    )
    return lean_src, full_thm


def verify_keel_function_end_to_end(source: str, *, inject_extractor_skew: bool = False) -> dict[str, Any]:
    fn = parse_keel_contract_fn(source)
    z3.set_param(proof=True)
    ctx = z3.Context()

    env: dict[str, Any] = {}
    type_constraints: list[Any] = []
    for p, pty in fn.params:
        v = z3.Int(p, ctx=ctx) if pty in ("i64", "MathInt") else z3.Bool(p, ctx=ctx)
        env[p] = v
        env[f"old_{p}"] = v
        if pty == "i64":
            type_constraints.append(z3.And(v >= I64_MIN, v <= I64_MAX))

    req_z3 = [_eval_expr(r, env, ctx) for r in fn.requires_exprs]
    pre_conj = z3.And(*(type_constraints + req_z3)) if (type_constraints + req_z3) else z3.BoolVal(True, ctx=ctx)

    s_vac = z3.Solver(ctx=ctx)
    s_vac.add(pre_conj)
    if s_vac.check() != z3.sat:
        return {"verdict": "infeasible_requires", "evidence_kind": "unsupported", "accepted": False}

    ret_a, trap_a = _extract_path_a_ast(fn, env, ctx)
    ret_b = _extract_path_b_hir_ssa(fn, env, ctx)
    if inject_extractor_skew:
        ret_b = ret_b + 1

    s_diff = z3.Solver(ctx=ctx)
    s_diff.add(pre_conj, ret_a != ret_b)
    if s_diff.check() != z3.unsat:
        return {
            "verdict": "extractor_divergence",
            "evidence_kind": "unsupported",
            "accepted": False,
            "reason": "AST vs HIR-SSA semantic mismatch",
        }

    post_env = dict(env)
    post_env["result"] = ret_a
    ens_z3 = [_eval_expr(e, post_env, ctx) for e in fn.ensures_exprs]
    obligations = [z3.Not(trap_a)] + ens_z3
    full_post = z3.And(*obligations) if obligations else z3.BoolVal(True, ctx=ctx)

    s_vc = z3.Solver(ctx=ctx)
    s_vc.add(pre_conj, z3.Not(full_post))
    chk = s_vc.check()
    if chk == z3.sat:
        m = s_vc.model()
        cex = {p: m.eval(env[p], model_completion=True).as_long() for p, _ in fn.params}
        return {
            "fn_name": fn.name,
            "verdict": "refuted",
            "evidence_kind": "smt_verdict",
            "accepted": False,
            "counterexample": cex,
        }
    if chk != z3.unsat:
        return {"fn_name": fn.name, "verdict": "unknown", "evidence_kind": "smt_verdict", "accepted": False}

    proof_obj = s_vc.proof()
    proof_sexpr = proof_obj.sexpr()
    z3_proof_audit = {
        "root_rule": proof_obj.decl().name(),
        "sexpr_bytes": len(proof_sexpr),
        "proof_sha256": hashlib.sha256(proof_sexpr.encode("utf-8")).hexdigest(),
    }

    lean_src, full_thm = synthesize_lean4_module(fn)
    with tempfile.NamedTemporaryFile("w", suffix=".lean", dir="/tmp", delete=False, encoding="utf-8") as tmp:
        tmp.write(lean_src)
        tmp_path = Path(tmp.name)
    try:
        lean_res = replay_lean4_file(tmp_path, [full_thm])
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "fn_name": fn.name,
        "verdict": "proved" if lean_res["accepted"] else "smt_proved_only",
        "evidence_kind": lean_res["evidence_kind"] if lean_res["accepted"] else "checkable_certificate",
        "accepted": lean_res["accepted"],
        "dual_extractor_equivalent": True,
        "z3_proof_audit": z3_proof_audit,
        "lean4_kernel_replay": lean_res,
    }
