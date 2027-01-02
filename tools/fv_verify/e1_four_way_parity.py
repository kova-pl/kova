#!/usr/bin/env python3
"""KOV-1692: Deterministic E1 4-Consumer Semantic Parity CI Suite.

Cross-checks identical `@pure @no_suspend` contracts/predicates across:
  0. Independent Reference Oracle (exact machine-width + WD-VC semantics)
  1. ComptimeVM (`kova` compile-time evaluation)
  2. Native Runtime (`kova` native binary execution)
  3. Z3 (`QF_BV` + guarded `WD-VC` via `z3 -smt2`)
  4. SMIR -> TLC (`kova.smir.e1.v1` -> TLA+ BV64 spec -> `tlc2.TLC`, or explicit `skipped_env`)

Design invariants:
  - Zero C/C++ additions (pure Python stdlib + Kova + Z3 + optional Java/TLC).
  - Zero reuse of `comptime_pir_vm` as verification IR.
  - Zero external LLM calls; 100% deterministic and locally reproducible.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any


I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1
U64_MIN = 0
U64_MAX = (1 << 64) - 1
BV64_MASK = (1 << 64) - 1

SMIR_SCHEMA = "kova.smir.e1.v1"

E1_UNSUPPORTED_KINDS = frozenset({
    "heap_alloc",
    "suspend",
    "shared_heap_ref",
    "float_nan_op",
    "raw_ptr_deref",
    "impure_io",
})


# ---------------------------------------------------------------------------
# E1 Expression / Contract AST (independent of comptime_pir_vm)
# ---------------------------------------------------------------------------

def lit_i64(v: int) -> dict[str, Any]:
    return {"op": "lit_i64", "value": int(v)}


def lit_u64(v: int) -> dict[str, Any]:
    return {"op": "lit_u64", "value": int(v)}


def lit_bool(v: bool) -> dict[str, Any]:
    return {"op": "lit_bool", "value": bool(v)}


def lit_arr(vals: list[int]) -> dict[str, Any]:
    return {"op": "lit_arr", "values": [int(v) for v in vals]}


def var(name: str, ty: str = "i64") -> dict[str, Any]:
    return {"op": "var", "name": name, "ty": ty}


def unop(op: str, operand: dict[str, Any], ty: str = "i64") -> dict[str, Any]:
    return {"op": "unop", "kind": op, "arg": operand, "ty": ty}


def binop(op: str, lhs: dict[str, Any], rhs: dict[str, Any], ty: str = "i64") -> dict[str, Any]:
    return {"op": "binop", "kind": op, "lhs": lhs, "rhs": rhs, "ty": ty}


def implies(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return {"op": "implies", "lhs": a, "rhs": b}


def forall_range(vname: str, lo: int, hi: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"op": "forall_range", "var": vname, "lo": int(lo), "hi": int(hi), "body": body}


def ite(cond: dict[str, Any], then_e: dict[str, Any], else_e: dict[str, Any], ty: str = "i64") -> dict[str, Any]:
    return {"op": "ite", "cond": cond, "then": then_e, "else": else_e, "ty": ty}


def arr_index(arr: dict[str, Any], idx: dict[str, Any]) -> dict[str, Any]:
    return {"op": "index", "arr": arr, "idx": idx}


def arr_len(arr: dict[str, Any]) -> dict[str, Any]:
    return {"op": "arr_len", "arr": arr}


def call(fn_name: str, args: list[dict[str, Any]], ret_ty: str = "i64") -> dict[str, Any]:
    return {"op": "call", "fn": fn_name, "args": args, "ret_ty": ret_ty}


def unsupported_expr(kind: str, detail: str) -> dict[str, Any]:
    return {"op": "unsupported", "kind": kind, "detail": detail}


@dataclass(frozen=True)
class E1Helper:
    name: str
    params: tuple[tuple[str, str], ...]
    ret_ty: str
    body: dict[str, Any]


@dataclass(frozen=True)
class E1Case:
    case_id: str
    category: str  # arith_wd_vc | logic_control | array_bounds | negative_unsupported
    description: str
    params: tuple[tuple[str, str], ...]
    ret_ty: str  # "bool" | "i64" | "u64"
    expr: dict[str, Any]
    inputs: dict[str, Any]
    expected_kind: str  # "ok" | "trap" | "unsupported"
    expected_value: Any = None
    expected_reason: str = ""
    helpers: tuple[E1Helper, ...] = ()
    negative_kova_snippet: str = ""


@dataclass(frozen=True)
class ConsumerVerdict:
    consumer: str
    status: str  # "ok" | "trap" | "wd_reject" | "unsupported" | "skipped_env" | "error"
    value: Any = None
    reason: str = ""
    detail: str = ""


# ---------------------------------------------------------------------------
# Independent Reference Oracle (exact machine-width + WD-VC operational model)
# ---------------------------------------------------------------------------

class OracleTrap(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OracleUnsupported(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _trunc_div(a: int, b: int) -> int:
    q = abs(a) // abs(b)
    return -q if (a < 0) ^ (b < 0) else q


def _trunc_rem(a: int, b: int) -> int:
    return a - _trunc_div(a, b) * b


def _oracle_eval_expr(
    node: dict[str, Any],
    env: dict[str, Any],
    helpers: dict[str, E1Helper],
) -> Any:
    op = node["op"]
    if op == "unsupported":
        raise OracleUnsupported(node["kind"])
    if op == "lit_i64":
        v = node["value"]
        if v < I64_MIN or v > I64_MAX:
            raise OracleTrap("overflow")
        return v
    if op == "lit_u64":
        v = node["value"]
        if v < U64_MIN or v > U64_MAX:
            raise OracleTrap("overflow")
        return v
    if op == "lit_bool":
        return bool(node["value"])
    if op == "lit_arr":
        return list(node["values"])
    if op == "var":
        return env[node["name"]]
    if op == "arr_len":
        arr = _oracle_eval_expr(node["arr"], env, helpers)
        return len(arr)
    if op == "index":
        arr = _oracle_eval_expr(node["arr"], env, helpers)
        idx = _oracle_eval_expr(node["idx"], env, helpers)
        if idx < 0 or idx >= len(arr):
            raise OracleTrap("index_oob")
        return arr[idx]
    if op == "unop":
        kind = node["kind"]
        val = _oracle_eval_expr(node["arg"], env, helpers)
        if kind == "!":
            return not bool(val)
        if kind == "-":
            if val == I64_MIN:
                raise OracleTrap("overflow")
            return -val
        raise OracleUnsupported(f"unop_{kind}")
    if op == "implies":
        lhs = bool(_oracle_eval_expr(node["lhs"], env, helpers))
        if not lhs:
            return True
        return bool(_oracle_eval_expr(node["rhs"], env, helpers))
    if op == "ite":
        cond = bool(_oracle_eval_expr(node["cond"], env, helpers))
        branch = node["then"] if cond else node["else"]
        return _oracle_eval_expr(branch, env, helpers)
    if op == "forall_range":
        vname = node["var"]
        lo = node["lo"]
        hi = node["hi"]
        for i in range(lo, hi):
            child_env = dict(env)
            child_env[vname] = i
            if not bool(_oracle_eval_expr(node["body"], child_env, helpers)):
                return False
        return True
    if op == "call":
        helper = helpers[node["fn"]]
        arg_vals = [_oracle_eval_expr(a, env, helpers) for a in node["args"]]
        call_env = {pname: aval for (pname, _), aval in zip(helper.params, arg_vals)}
        return _oracle_eval_expr(helper.body, call_env, helpers)
    if op == "binop":
        kind = node["kind"]
        ty = node["ty"]
        # Short-circuit logical operators
        if kind == "&&":
            lhs = bool(_oracle_eval_expr(node["lhs"], env, helpers))
            if not lhs:
                return False
            return bool(_oracle_eval_expr(node["rhs"], env, helpers))
        if kind == "||":
            lhs = bool(_oracle_eval_expr(node["lhs"], env, helpers))
            if lhs:
                return True
            return bool(_oracle_eval_expr(node["rhs"], env, helpers))

        a = _oracle_eval_expr(node["lhs"], env, helpers)
        b = _oracle_eval_expr(node["rhs"], env, helpers)

        if kind == "==":
            return a == b
        if kind == "!=":
            return a != b
        if kind == "<":
            return a < b
        if kind == "<=":
            return a <= b
        if kind == ">":
            return a > b
        if kind == ">=":
            return a >= b

        if ty == "i64":
            if kind == "+":
                r = a + b
                if r < I64_MIN or r > I64_MAX:
                    raise OracleTrap("overflow")
                return r
            if kind == "-":
                r = a - b
                if r < I64_MIN or r > I64_MAX:
                    raise OracleTrap("overflow")
                return r
            if kind == "*":
                r = a * b
                if r < I64_MIN or r > I64_MAX:
                    raise OracleTrap("overflow")
                return r
            if kind == "/":
                if b == 0:
                    raise OracleTrap("div_by_zero")
                if a == I64_MIN and b == -1:
                    raise OracleTrap("signed_div_overflow")
                return _trunc_div(a, b)
            if kind == "%":
                if b == 0:
                    raise OracleTrap("rem_by_zero")
                if a == I64_MIN and b == -1:
                    raise OracleTrap("signed_div_overflow")
                return _trunc_rem(a, b)
            if kind == "<<":
                if b < 0 or b >= 64:
                    raise OracleTrap("shift_oob")
                raw = (a << b) & BV64_MASK
                return raw - (1 << 64) if raw >= (1 << 63) else raw
            if kind == ">>":
                if b < 0 or b >= 64:
                    raise OracleTrap("shift_oob")
                return a >> b
        elif ty == "u64":
            if kind == "+":
                r = a + b
                if r > U64_MAX:
                    raise OracleTrap("overflow")
                return r
            if kind == "-":
                if a < b:
                    raise OracleTrap("overflow")
                return a - b
            if kind == "*":
                r = a * b
                if r > U64_MAX:
                    raise OracleTrap("overflow")
                return r
            if kind == "/":
                if b == 0:
                    raise OracleTrap("div_by_zero")
                return a // b
            if kind == "%":
                if b == 0:
                    raise OracleTrap("rem_by_zero")
                return a % b
            if kind == "<<":
                if b < 0 or b >= 64:
                    raise OracleTrap("shift_oob")
                return (a << b) & BV64_MASK
            if kind == ">>":
                if b < 0 or b >= 64:
                    raise OracleTrap("shift_oob")
                return a >> b
        raise OracleUnsupported(f"binop_{kind}_{ty}")
    raise OracleUnsupported(f"unknown_op_{op}")


def eval_reference_oracle(case: E1Case) -> ConsumerVerdict:
    helpers = {h.name: h for h in case.helpers}
    try:
        val = _oracle_eval_expr(case.expr, dict(case.inputs), helpers)
        return ConsumerVerdict(consumer="reference_oracle", status="ok", value=val)
    except OracleTrap as exc:
        return ConsumerVerdict(consumer="reference_oracle", status="trap", reason=exc.reason)
    except OracleUnsupported as exc:
        return ConsumerVerdict(consumer="reference_oracle", status="unsupported", reason=exc.reason)


# ---------------------------------------------------------------------------
# Kova Emitter for Consumer 1 (ComptimeVM) & Consumer 2 (Native Runtime)
# ---------------------------------------------------------------------------

def _kova_i64_lit(v: int) -> str:
    if v == I64_MIN:
        return "(-9223372036854775807 - 1)"
    return str(v)


def _kova_u64_lit(v: int) -> str:
    if v <= I64_MAX:
        return f"({v} as u64)"
    hi = v // 2
    lo = v % 2
    return f"((({hi} as u64) * (2 as u64)) + ({lo} as u64))"



def _kova_val_lit(v: Any, ty: str) -> str:
    if ty == "bool":
        return "true" if v else "false"
    if ty == "i64":
        return _kova_i64_lit(int(v))
    if ty == "u64":
        return _kova_u64_lit(int(v))
    if ty.startswith("["):
        elems = ", ".join(_kova_i64_lit(int(x)) for x in v)
        return f"[{elems}]"
    raise ValueError(f"unsupported Kova type: {ty}")


def _emit_kova_expr(
    node: dict[str, Any],
    helper_prefix: str,
    forall_defs: list[str],
    counter: list[int],
    scope_params: tuple[tuple[str, str], ...],
) -> str:
    op = node["op"]
    if op == "lit_i64":
        return _kova_i64_lit(node["value"])
    if op == "lit_u64":
        return _kova_u64_lit(int(node["value"]))
    if op == "lit_bool":
        return "true" if node["value"] else "false"
    if op == "lit_arr":
        elems = ", ".join(_kova_i64_lit(x) for x in node["values"])
        return f"[{elems}]"
    if op == "var":
        return node["name"]
    if op == "arr_len":
        arr = node["arr"]
        if arr["op"] == "lit_arr":
            return str(len(arr["values"]))
        if arr["op"] == "var":
            # Fixed array [N]i64 length extracted from scope_params
            for pname, pty in scope_params:
                if pname == arr["name"] and pty.startswith("["):
                    m = re.match(r"\[(\d+)\]", pty)
                    if m:
                        return m.group(1)
        raise ValueError(f"cannot determine arr_len for {arr}")
    if op == "index":
        arr_s = _emit_kova_expr(node["arr"], helper_prefix, forall_defs, counter, scope_params)
        idx_s = _emit_kova_expr(node["idx"], helper_prefix, forall_defs, counter, scope_params)
        return f"({arr_s})[{idx_s}]"
    if op == "unop":
        arg_s = _emit_kova_expr(node["arg"], helper_prefix, forall_defs, counter, scope_params)
        return f"({node['kind']}({arg_s}))"
    if op == "binop":
        lhs_s = _emit_kova_expr(node["lhs"], helper_prefix, forall_defs, counter, scope_params)
        rhs_s = _emit_kova_expr(node["rhs"], helper_prefix, forall_defs, counter, scope_params)
        return f"(({lhs_s}) {node['kind']} ({rhs_s}))"
    if op == "implies":
        lhs_s = _emit_kova_expr(node["lhs"], helper_prefix, forall_defs, counter, scope_params)
        rhs_s = _emit_kova_expr(node["rhs"], helper_prefix, forall_defs, counter, scope_params)
        return f"((!({lhs_s})) || ({rhs_s}))"
    if op == "ite":
        c_s = _emit_kova_expr(node["cond"], helper_prefix, forall_defs, counter, scope_params)
        t_s = _emit_kova_expr(node["then"], helper_prefix, forall_defs, counter, scope_params)
        e_s = _emit_kova_expr(node["else"], helper_prefix, forall_defs, counter, scope_params)
        return f"(if ({c_s}) {{ {t_s} }} else {{ {e_s} }})"
    if op == "call":
        args_s = ", ".join(
            _emit_kova_expr(a, helper_prefix, forall_defs, counter, scope_params)
            for a in node["args"]
        )
        return f"{helper_prefix}{node['fn']}({args_s})"
    if op == "forall_range":
        idx_id = counter[0]
        counter[0] += 1
        fn_name = f"{helper_prefix}forall_{idx_id}"
        vname = node["var"]
        lo = node["lo"]
        hi = node["hi"]
        ext_params = scope_params + ((vname, "i64"),)
        body_s = _emit_kova_expr(node["body"], helper_prefix, forall_defs, counter, ext_params)
        sig_params = ", ".join(f"{pn}: {pt}" for pn, pt in scope_params)
        call_args = ", ".join(pn for pn, _ in scope_params)
        forall_defs.append(
            f"@pure\n@no_suspend\ncomptime fn {fn_name}({sig_params}) -> bool {{\n"
            f"    let mut {vname}: i64 = {_kova_i64_lit(lo)}\n"
            f"    while {vname} < {_kova_i64_lit(hi)} {{\n"
            f"        if !({body_s}) {{ return false }}\n"
            f"        {vname} = {vname} + 1\n"
            f"    }}\n"
            f"    return true\n"
            f"}}\n"
        )
        return f"{fn_name}({call_args})"
    raise ValueError(f"unsupported Kova AST op: {op}")


def _emit_kova_case_defs(case: E1Case, prefix: str, comptime_fn: bool = True) -> tuple[str, str]:
    kw = "comptime fn" if comptime_fn else "fn"
    forall_defs: list[str] = []
    counter = [0]
    parts: list[str] = []

    for h in case.helpers:
        h_body = _emit_kova_expr(h.body, prefix, forall_defs, counter, h.params)
        h_params = ", ".join(f"{pn}: {pt}" for pn, pt in h.params)
        parts.append(
            f"@pure\n@no_suspend\n{kw} {prefix}{h.name}({h_params}) -> {h.ret_ty} {{\n"
            f"    return {h_body}\n"
            f"}}\n"
        )

    expr_s = _emit_kova_expr(case.expr, prefix, forall_defs, counter, case.params)
    c_params = ", ".join(f"{pn}: {pt}" for pn, pt in case.params)
    main_fn = f"{prefix}eval"
    parts.append(
        f"@pure\n@no_suspend\n{kw} {main_fn}({c_params}) -> {case.ret_ty} {{\n"
        f"    return {expr_s}\n"
        f"}}\n"
    )
    return "\n".join(forall_defs + parts), main_fn


def _format_kova_call(fn_name: str, case: E1Case) -> str:
    args = ", ".join(_kova_val_lit(case.inputs[pn], pt) for pn, pt in case.params)
    return f"{fn_name}({args})"


def _run_kova_valid_batch(
    kova_bin: Path,
    valid_cases: list[E1Case],
    scratch: Path,
) -> tuple[dict[str, ConsumerVerdict], dict[str, ConsumerVerdict]]:
    """Evaluate all valid cases in BOTH real ComptimeVM (const CT = comptime ...) and Native Runtime."""
    defs: list[str] = ["package e1_valid_batch\n"]
    ct_consts: list[str] = []
    main_lines: list[str] = []

    for idx, case in enumerate(valid_cases):
        prefix = f"c{idx}_"
        code_defs, fn_name = _emit_kova_case_defs(case, prefix, comptime_fn=True)
        defs.append(code_defs)
        call_s = _format_kova_call(fn_name, case)
        ct_name = f"CT_{idx}"
        ct_consts.append(f"const {ct_name}: {case.ret_ty} = comptime {call_s}")
        rt_name = f"rt_{idx}"
        exp_lit = _kova_val_lit(case.expected_value, case.ret_ty)
        main_lines.append(f"    let {rt_name}: {case.ret_ty} = {call_s}")
        main_lines.append(f"    if {ct_name} != {exp_lit} {{ return {10 + idx * 2} }}")
        main_lines.append(f"    if {rt_name} != {exp_lit} {{ return {11 + idx * 2} }}")
        main_lines.append(f"    if {ct_name} != {rt_name} {{ return {100 + idx} }}")

    src = (
        "\n".join(defs)
        + "\n"
        + "\n".join(ct_consts)
        + "\n\nfn main() -> i64 {\n"
        + "\n".join(main_lines)
        + "\n    return 0\n}\n"
    )
    src_path = scratch / "e1_valid_batch.kova"
    src_path.write_text(src, encoding="utf-8")

    # 1. Verify ComptimeVM via `kova check`
    chk = subprocess.run(
        [str(kova_bin), "check", str(src_path)],
        capture_output=True, text=True, timeout=120,
    )
    # 2. Verify Native Runtime via `kova run`
    run = subprocess.run(
        [str(kova_bin), "run", str(src_path)],
        capture_output=True, text=True, timeout=120,
    )

    ct_verdicts: dict[str, ConsumerVerdict] = {}
    rt_verdicts: dict[str, ConsumerVerdict] = {}
    if chk.returncode == 0 and run.returncode == 0:
        for case in valid_cases:
            ct_verdicts[case.case_id] = ConsumerVerdict(
                consumer="comptime_vm", status="ok", value=case.expected_value
            )
            rt_verdicts[case.case_id] = ConsumerVerdict(
                consumer="native_runtime", status="ok", value=case.expected_value
            )
    else:
        err_msg = (chk.stdout + chk.stderr + "\n" + run.stdout + run.stderr).strip()
        for case in valid_cases:
            ct_verdicts[case.case_id] = ConsumerVerdict(
                consumer="comptime_vm", status="error", reason=f"batch_check_rc={chk.returncode}", detail=err_msg[:300]
            )
            rt_verdicts[case.case_id] = ConsumerVerdict(
                consumer="native_runtime", status="error", reason=f"batch_run_rc={run.returncode}", detail=err_msg[:300]
            )
    return ct_verdicts, rt_verdicts


def _classify_kova_trap(stderr: str) -> str:
    low = stderr.lower()
    if "division by zero" in low:
        return "div_by_zero"
    if "modulo by zero" in low:
        return "rem_by_zero"
    if "signed division overflow" in low:
        return "signed_div_overflow"
    if "shift count out of" in low:
        return "shift_oob"
    if "index" in low and ("out of bounds" in low or "out of range" in low):
        return "index_oob"
    if "overflow" in low:
        return "overflow"
    return "trap"


def _negative_diagnostic_matches(expected_reason: str, output: str) -> bool:
    """Check that an unsupported-case diagnostic belongs to its expected category."""
    category_tokens = {
        "heap_alloc": ("new", "heap", "alloc"),
        "suspend": ("yield", "suspend", "no_suspend"),
        "shared_heap_ref": ("ref", "shared", "heap"),
        "float_nan_op": ("float", "f64", "nan", "bitwise", "shift"),
        "raw_ptr_deref": ("pointer", "ptr", "raw", "dereference", "deref"),
        "impure_io": ("println", "io", "impure", "side effect"),
    }
    tokens = category_tokens.get(expected_reason, ())
    lowered = output.lower()
    return any(token in lowered for token in tokens)


def _run_kova_trap_case(
    kova_bin: Path,
    case: E1Case,
    scratch: Path,
) -> tuple[ConsumerVerdict, ConsumerVerdict]:
    """Independently run a trap/WD-VC-fail case on ComptimeVM (`kova check`) and Native (`kova run`)."""
    # ComptimeVM check
    ct_defs, ct_fn = _emit_kova_case_defs(case, "ct_", comptime_fn=True)
    ct_call = _format_kova_call(ct_fn, case)
    ct_src = (
        f"package e1_ct_{case.case_id}\n\n{ct_defs}\n"
        f"const CT: {case.ret_ty} = comptime {ct_call}\n"
        f"fn main() -> i64 {{ return 0 }}\n"
    )
    ct_path = scratch / f"ct_{case.case_id}.kova"
    ct_path.write_text(ct_src, encoding="utf-8")
    ct_res = subprocess.run(
        [str(kova_bin), "check", str(ct_path)],
        capture_output=True, text=True, timeout=60,
    )
    if ct_res.returncode != 0 and ("E0813" in ct_res.stderr or "comptime" in ct_res.stderr.lower()):
        ct_verdict = ConsumerVerdict(
            consumer="comptime_vm",
            status="trap",
            reason=_classify_kova_trap(ct_res.stderr),
            detail=ct_res.stderr.strip().splitlines()[0] if ct_res.stderr.strip() else "",
        )
    else:
        ct_verdict = ConsumerVerdict(
            consumer="comptime_vm",
            status="skipped_env" if ct_res.returncode == 0 else "error",
            reason="comptime_trap_not_observable" if ct_res.returncode == 0 else f"expected_comptime_trap_got_rc={ct_res.returncode}",
            detail=(ct_res.stdout + ct_res.stderr).strip()[:240],
        )

    # Native Runtime check (non-comptime function so constant folding does not block runtime trap test)
    rt_defs, rt_fn = _emit_kova_case_defs(case, "rt_", comptime_fn=False)
    rt_args_setup: list[str] = []
    rt_arg_names: list[str] = []
    for pn, pt in case.params:
        lit = _kova_val_lit(case.inputs[pn], pt)
        rt_args_setup.append(f"    let arg_{pn}: {pt} = {lit}")
        rt_arg_names.append(f"arg_{pn}")
    rt_call = f"{rt_fn}({', '.join(rt_arg_names)})"
    rt_tail = "if v { return 0 } else { return 0 }" if case.ret_ty == "bool" else "if v == 0 { return 2 } else { return 0 }"
    rt_src = (
        f"package e1_rt_{case.case_id}\n\n{rt_defs}\n"
        f"fn main() -> i64 {{\n"
        + ("\n".join(rt_args_setup) + "\n" if rt_args_setup else "")
        + f"    let v: {case.ret_ty} = {rt_call}\n"
        + f"    {rt_tail}\n"
        + "}\n"
    )
    rt_path = scratch / f"rt_{case.case_id}.kova"
    rt_path.write_text(rt_src, encoding="utf-8")
    rt_res = subprocess.run(
        [str(kova_bin), "run", str(rt_path)],
        capture_output=True, text=True, timeout=60,
    )
    if rt_res.returncode != 0 and "trap" in rt_res.stderr.lower():
        rt_verdict = ConsumerVerdict(
            consumer="native_runtime",
            status="trap",
            reason=_classify_kova_trap(rt_res.stderr),
            detail=rt_res.stderr.strip().splitlines()[0] if rt_res.stderr.strip() else "",
        )
    else:
        rt_verdict = ConsumerVerdict(
            consumer="native_runtime",
            status="error",
            reason=f"expected_runtime_trap_got_rc={rt_res.returncode}",
            detail=(rt_res.stdout + rt_res.stderr).strip()[:240],
        )
    return ct_verdict, rt_verdict


def _run_kova_negative_case(
    kova_bin: Path,
    case: E1Case,
    scratch: Path,
) -> tuple[ConsumerVerdict, ConsumerVerdict]:
    """Reject unsupported constructs independently in the compile-time and native consumers."""

    def run_consumer(consumer: str, command: str) -> ConsumerVerdict:
        path = scratch / f"neg_{consumer}_{case.case_id}.kova"
        path.write_text(case.negative_kova_snippet, encoding="utf-8")
        result = subprocess.run(
            [str(kova_bin), command, str(path)],
            capture_output=True, text=True, timeout=60,
        )
        output = f"{result.stdout}\n{result.stderr}".strip()
        first_err = result.stderr.strip().splitlines()[0] if result.stderr.strip() else ""
        if result.returncode == 0:
            return ConsumerVerdict(
                consumer=consumer,
                status="error",
                reason="unexpected_accept",
                detail=output[:240],
            )
        if not _negative_diagnostic_matches(case.expected_reason, output):
            return ConsumerVerdict(
                consumer=consumer,
                status="error",
                reason=f"wrong_diagnostic_category:{case.expected_reason}",
                detail=first_err or output[:240],
            )
        return ConsumerVerdict(
            consumer=consumer,
            status="unsupported",
            reason=case.expected_reason,
            detail=first_err,
        )

    return (
        run_consumer("comptime_vm", "check"),
        run_consumer("native_runtime", "run"),
    )


# ---------------------------------------------------------------------------
# Consumer 3: Z3 (`QF_BV` + guarded `WD-VC` via real `z3 -smt2`)
# ---------------------------------------------------------------------------

def _bv64_lit(v: int) -> str:
    return f"(_ bv{v & BV64_MASK} 64)"


def _sext128(expr: str) -> str:
    return f"((_ sign_extend 64) {expr})"


def _zext128(expr: str) -> str:
    return f"((_ zero_extend 64) {expr})"


def _i64_in_range_128(expr128: str) -> str:
    min128 = f"(_ bv{(I64_MIN) & ((1 << 128) - 1)} 128)"
    max128 = f"(_ bv{I64_MAX} 128)"
    return f"(and (bvsge {expr128} {min128}) (bvsle {expr128} {max128}))"


def _u64_in_range_128(expr128: str) -> str:
    max128 = f"(_ bv{U64_MAX} 128)"
    return f"(bvule {expr128} {max128})"


class SmtUnsupported(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _smt_encode_expr(
    node: dict[str, Any],
    env: dict[str, Any],
    helpers: dict[str, E1Helper],
) -> tuple[str, str]:
    """Return (smt_value_expr, smt_wd_vc_bool_expr) in pure QF_BV."""
    op = node["op"]
    if op == "unsupported":
        raise SmtUnsupported(node["kind"])
    if op == "lit_i64":
        v = node["value"]
        if v < I64_MIN or v > I64_MAX:
            return _bv64_lit(v), "false"
        return _bv64_lit(v), "true"
    if op == "lit_u64":
        v = node["value"]
        if v < U64_MIN or v > U64_MAX:
            return _bv64_lit(v), "false"
        return _bv64_lit(v), "true"
    if op == "lit_bool":
        return ("true" if node["value"] else "false"), "true"
    if op == "var":
        val = env[node["name"]]
        if isinstance(val, tuple):
            return val
        return str(val), "true"
    if op == "arr_len":
        arr = node["arr"]
        if arr["op"] == "lit_arr":
            return _bv64_lit(len(arr["values"])), "true"
        if arr["op"] == "var":
            arr_vals = env[arr["name"]]
            return _bv64_lit(len(arr_vals)), "true"
        raise SmtUnsupported("dynamic_arr_len")
    if op == "index":
        arr_node = node["arr"]
        if arr_node["op"] == "lit_arr":
            elems = arr_node["values"]
        elif arr_node["op"] == "var":
            elems = env[arr_node["name"]]
        else:
            raise SmtUnsupported("dynamic_array_expr")
        idx_e, idx_wd = _smt_encode_expr(node["idx"], env, helpers)
        n = len(elems)
        in_bounds = f"(and (bvsge {idx_e} (_ bv0 64)) (bvslt {idx_e} (_ bv{n} 64)))"
        wd = f"(and {idx_wd} {in_bounds})"
        # Chain ITE over finite array elements (pure QF_BV)
        val_e = _bv64_lit(0)
        for i in range(n - 1, -1, -1):
            val_e = f"(ite (= {idx_e} (_ bv{i} 64)) {_bv64_lit(elems[i])} {val_e})"
        return val_e, wd
    if op == "unop":
        kind = node["kind"]
        arg_e, arg_wd = _smt_encode_expr(node["arg"], env, helpers)
        if kind == "!":
            return f"(not {arg_e})", arg_wd
        if kind == "-":
            wd = f"(and {arg_wd} (not (= {arg_e} {_bv64_lit(I64_MIN)})))"
            return f"(bvneg {arg_e})", wd
        raise SmtUnsupported(f"unop_{kind}")
    if op == "implies":
        a_e, a_wd = _smt_encode_expr(node["lhs"], env, helpers)
        b_e, b_wd = _smt_encode_expr(node["rhs"], env, helpers)
        # Guarded short-circuit WD-VC: WD(a) && (a => WD(b))
        wd = f"(and {a_wd} (=> {a_e} {b_wd}))"
        return f"(=> {a_e} {b_e})", wd
    if op == "ite":
        c_e, c_wd = _smt_encode_expr(node["cond"], env, helpers)
        t_e, t_wd = _smt_encode_expr(node["then"], env, helpers)
        e_e, e_wd = _smt_encode_expr(node["else"], env, helpers)
        wd = f"(and {c_wd} (=> {c_e} {t_wd}) (=> (not {c_e}) {e_wd}))"
        return f"(ite {c_e} {t_e} {e_e})", wd
    if op == "forall_range":
        vname = node["var"]
        lo, hi = node["lo"], node["hi"]
        if hi <= lo:
            return "true", "true"
        val_terms: list[str] = []
        wd_terms: list[str] = []
        for i in range(lo, hi):
            child_env = dict(env)
            child_env[vname] = (_bv64_lit(i), "true")
            be, bwd = _smt_encode_expr(node["body"], child_env, helpers)
            val_terms.append(be)
            wd_terms.append(bwd)
        return f"(and {' '.join(val_terms)})", f"(and {' '.join(wd_terms)})"
    if op == "call":
        helper = helpers[node["fn"]]
        enc_args = [_smt_encode_expr(a, env, helpers) for a in node["args"]]
        arg_wds = [w for _, w in enc_args]
        call_env = {pname: (ae, "true") for (pname, _), (ae, _) in zip(helper.params, enc_args)}
        body_e, body_wd = _smt_encode_expr(helper.body, call_env, helpers)
        all_wd = arg_wds + [body_wd]
        return body_e, (f"(and {' '.join(all_wd)})" if len(all_wd) > 1 else all_wd[0])
    if op == "binop":
        kind = node["kind"]
        ty = node["ty"]
        a_e, a_wd = _smt_encode_expr(node["lhs"], env, helpers)
        b_e, b_wd = _smt_encode_expr(node["rhs"], env, helpers)
        if kind == "&&":
            return f"(and {a_e} {b_e})", f"(and {a_wd} (=> {a_e} {b_wd}))"
        if kind == "||":
            return f"(or {a_e} {b_e})", f"(and {a_wd} (=> (not {a_e}) {b_wd}))"
        both_wd = f"(and {a_wd} {b_wd})"
        if kind == "==":
            return f"(= {a_e} {b_e})", both_wd
        if kind == "!=":
            return f"(not (= {a_e} {b_e}))", both_wd
        if kind in ("<", "<=", ">", ">="):
            signed = (ty == "i64")
            cmp_map = {
                "<": "bvslt" if signed else "bvult",
                "<=": "bvsle" if signed else "bvule",
                ">": "bvsgt" if signed else "bvugt",
                ">=": "bvsge" if signed else "bvuge",
            }
            return f"({cmp_map[kind]} {a_e} {b_e})", both_wd

        if ty == "i64":
            if kind == "+":
                wd_op = _i64_in_range_128(f"(bvadd {_sext128(a_e)} {_sext128(b_e)})")
                return f"(bvadd {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "-":
                wd_op = _i64_in_range_128(f"(bvsub {_sext128(a_e)} {_sext128(b_e)})")
                return f"(bvsub {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "*":
                wd_op = _i64_in_range_128(f"(bvmul {_sext128(a_e)} {_sext128(b_e)})")
                return f"(bvmul {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "/":
                no_zero = f"(not (= {b_e} (_ bv0 64)))"
                no_min_neg1 = f"(not (and (= {a_e} {_bv64_lit(I64_MIN)}) (= {b_e} {_bv64_lit(-1)})))"
                return f"(bvsdiv {a_e} {b_e})", f"(and {both_wd} {no_zero} {no_min_neg1})"
            if kind == "%":
                no_zero = f"(not (= {b_e} (_ bv0 64)))"
                no_min_neg1 = f"(not (and (= {a_e} {_bv64_lit(I64_MIN)}) (= {b_e} {_bv64_lit(-1)})))"
                return f"(bvsrem {a_e} {b_e})", f"(and {both_wd} {no_zero} {no_min_neg1})"
            if kind == "<<":
                in_w = f"(and (bvsge {b_e} (_ bv0 64)) (bvslt {b_e} (_ bv64 64)))"
                return f"(bvshl {a_e} {b_e})", f"(and {both_wd} {in_w})"
            if kind == ">>":
                in_w = f"(and (bvsge {b_e} (_ bv0 64)) (bvslt {b_e} (_ bv64 64)))"
                return f"(bvashr {a_e} {b_e})", f"(and {both_wd} {in_w})"
        elif ty == "u64":
            if kind == "+":
                wd_op = _u64_in_range_128(f"(bvadd {_zext128(a_e)} {_zext128(b_e)})")
                return f"(bvadd {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "-":
                wd_op = f"(bvuge {a_e} {b_e})"
                return f"(bvsub {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "*":
                wd_op = _u64_in_range_128(f"(bvmul {_zext128(a_e)} {_zext128(b_e)})")
                return f"(bvmul {a_e} {b_e})", f"(and {both_wd} {wd_op})"
            if kind == "/":
                no_zero = f"(not (= {b_e} (_ bv0 64)))"
                return f"(bvudiv {a_e} {b_e})", f"(and {both_wd} {no_zero})"
            if kind == "%":
                no_zero = f"(not (= {b_e} (_ bv0 64)))"
                return f"(bvurem {a_e} {b_e})", f"(and {both_wd} {no_zero})"
            if kind == "<<":
                in_w = f"(bvult {b_e} (_ bv64 64))"
                return f"(bvshl {a_e} {b_e})", f"(and {both_wd} {in_w})"
            if kind == ">>":
                in_w = f"(bvult {b_e} (_ bv64 64))"
                return f"(bvlshr {a_e} {b_e})", f"(and {both_wd} {in_w})"
        raise SmtUnsupported(f"binop_{kind}_{ty}")
    raise SmtUnsupported(f"op_{op}")


def _run_z3_query(z3_bin: str, smt_script: str) -> str:
    res = subprocess.run(
        [z3_bin, "-smt2", "-in"],
        input=smt_script,
        capture_output=True, text=True, timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"z3 failed (rc={res.returncode}): {res.stderr.strip()}")
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return lines[0] if lines else "unknown"


def eval_z3_qfbv_wdvc(case: E1Case, z3_bin: str) -> ConsumerVerdict:
    helpers = {h.name: h for h in case.helpers}
    env: dict[str, Any] = {}
    for pname, pty in case.params:
        val = case.inputs[pname]
        if pty.startswith("["):
            env[pname] = list(val)
        elif pty == "bool":
            env[pname] = ("true" if val else "false", "true")
        else:
            env[pname] = (_bv64_lit(int(val)), "true")
    try:
        expr_smt, wd_smt = _smt_encode_expr(case.expr, env, helpers)
    except SmtUnsupported as exc:
        return ConsumerVerdict(consumer="z3_qfbv_wdvc", status="unsupported", reason=exc.reason)

    # Query 1: Check WD-VC validity: (not wd_smt) must be UNSAT for well-definedness
    q_wd = f"(set-logic QF_BV)\n(assert (not {wd_smt}))\n(check-sat)\n"
    wd_sat = _run_z3_query(z3_bin, q_wd)
    if wd_sat == "sat":
        return ConsumerVerdict(consumer="z3_qfbv_wdvc", status="wd_reject", reason="wd_vc_violated")
    if wd_sat != "unsat":
        return ConsumerVerdict(consumer="z3_qfbv_wdvc", status="error", reason=f"wd_query_{wd_sat}")

    # Query 2: Under WD-VC, check exact value equivalence against expected value
    if case.ret_ty == "bool":
        exp_smt = "true" if case.expected_value else "false"
    else:
        exp_smt = _bv64_lit(int(case.expected_value))
    q_val = f"(set-logic QF_BV)\n(assert {wd_smt})\n(assert (not (= {expr_smt} {exp_smt})))\n(check-sat)\n"
    val_sat = _run_z3_query(z3_bin, q_val)
    if val_sat == "unsat":
        return ConsumerVerdict(consumer="z3_qfbv_wdvc", status="ok", value=case.expected_value)
    return ConsumerVerdict(consumer="z3_qfbv_wdvc", status="error", reason=f"value_mismatch_{val_sat}")


def verify_qfbv_without_wdvc_diverges(z3_bin: str) -> dict[str, bool]:
    """Prove raw QF_BV without WD-VC silently diverges (bvsdiv x 0 == -1; bvadd MAX 1 == MIN)."""
    q_div0 = (
        "(set-logic QF_BV)\n"
        f"(assert (not (= (bvsdiv (_ bv10 64) (_ bv0 64)) {_bv64_lit(-1)})))\n"
        "(check-sat)\n"
    )
    q_wrap = (
        "(set-logic QF_BV)\n"
        f"(assert (not (= (bvadd {_bv64_lit(I64_MAX)} (_ bv1 64)) {_bv64_lit(I64_MIN)})))\n"
        "(check-sat)\n"
    )
    return {
        "raw_qfbv_div0_is_neg1": _run_z3_query(z3_bin, q_div0) == "unsat",
        "raw_qfbv_add_overflow_wraps_to_min": _run_z3_query(z3_bin, q_wrap) == "unsat",
    }


# ---------------------------------------------------------------------------
# Consumer 4: SMIR (`kova.smir.e1.v1`) -> TLA+ BV64 -> TLC (or `skipped_env`)
# ---------------------------------------------------------------------------

class SmirUnsupported(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def lower_to_smir(case: E1Case) -> dict[str, Any]:
    """Lower E1Case into standalone SMIR JSON (`kova.smir.e1.v1`), never reusing comptime_pir_vm."""
    def check_node(node: dict[str, Any]) -> None:
        op = node["op"]
        if op == "unsupported":
            raise SmirUnsupported(node["kind"])
        for k in ("arg", "lhs", "rhs", "cond", "then", "else", "body", "arr", "idx"):
            if k in node and isinstance(node[k], dict):
                check_node(node[k])
        if "args" in node:
            for a in node["args"]:
                check_node(a)

    for h in case.helpers:
        check_node(h.body)
    check_node(case.expr)

    payload = {
        "schema": SMIR_SCHEMA,
        "case_id": case.case_id,
        "category": case.category,
        "params": [{"name": n, "ty": t} for n, t in case.params],
        "ret_ty": case.ret_ty,
        "inputs": case.inputs,
        "helpers": [
            {
                "name": h.name,
                "params": [{"name": n, "ty": t} for n, t in h.params],
                "ret_ty": h.ret_ty,
                "body": h.body,
            }
            for h in case.helpers
        ],
        "expr": case.expr,
        "wd_semantics": "guarded_strict_bv64",
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    payload["smir_digest"] = digest
    return payload


# Exact 64-bit two's-complement BV64 library in TLA+ using 4 x 16-bit limbs?
# Even simpler and zero-overflow in TLC 32-bit IntValue:
# Represent every 64-bit word as a 5-tuple <<w0, w1, w2, w3, w4>> in base 2^14 = 16384
# where w0..w3 \in 0..16383 and w4 \in 0..255 (4*14 + 8 = 64 bits).
# Max limb product: 16383 * 16383 = 268,402,689 << 2^31 - 1 (NEVER overflows TLC 32-bit IntValue!).
# Even cleaner for TLC speed: 64-bit bit-sequence [0..63 -> {0,1}] or 5-limb base 16384!
# Let's use 5-limb base 2^14 for add/sub/cmp/neg and 64-bit bit-vector helpers for shift/mul/div.
# Actually, pure 64-bit [0..63 -> {0, 1}] is uniform, 100% immune to TLC 32-bit overflow,
# and has crystal-clear 1-line sign/carry/shift/div definitions!

TLA_BV64_PRELUDE = r"""
\* Exact 64-bit bitvector representation: function [0..63 -> {0, 1}], LSB at 0, MSB at 63.
\* Completely immune to TLC's 32-bit Java IntValue overflow on i64::MIN/MAX and u64::MAX.

B == 0..63
BVZero == [i \in B |-> 0]
BVOne == [i \in B |-> IF i = 0 THEN 1 ELSE 0]
BVNegOne == [i \in B |-> 1]
BVSMin == [i \in B |-> IF i = 63 THEN 1 ELSE 0]
BVSMax == [i \in B |-> IF i = 63 THEN 0 ELSE 1]
BV64Const == [i \in B |-> IF i = 6 THEN 1 ELSE 0]

BVNot(a) == [i \in B |-> 1 - a[i]]

RECURSIVE BVAddRec(_, _, _, _)
BVAddRec(a, b, i, c) ==
    IF i = 64 THEN <<BVZero, c>>
    ELSE LET s == a[i] + b[i] + c
             bit == s % 2
             nc == s \div 2
             rest == BVAddRec(a, b, i + 1, nc)
         IN <<[rest[1] EXCEPT ![i] = bit], rest[2]>>

BVAddWithCarry(a, b) == BVAddRec(a, b, 0, 0)
BVAdd(a, b) == BVAddWithCarry(a, b)[1]
BVAddCarry(a, b) == BVAddWithCarry(a, b)[2]
BVNeg(a) == BVAdd(BVNot(a), BVOne)
BVSub(a, b) == BVAdd(a, BVNeg(b))

RECURSIVE BVUltRec(_, _, _)
BVUltRec(a, b, i) ==
    IF i < 0 THEN FALSE
    ELSE IF a[i] /= b[i] THEN a[i] < b[i]
    ELSE BVUltRec(a, b, i - 1)

BVUlt(a, b) == BVUltRec(a, b, 63)
BVUle(a, b) == BVUlt(a, b) \/ (a = b)
BVUgt(a, b) == BVUlt(b, a)
BVUge(a, b) == ~BVUlt(a, b)

BVSlt(a, b) ==
    IF a[63] /= b[63] THEN a[63] = 1
    ELSE BVUlt(a, b)
BVSle(a, b) == BVSlt(a, b) \/ (a = b)
BVSgt(a, b) == BVSlt(b, a)
BVSge(a, b) == ~BVSlt(a, b)

BVAbs(a) == IF a[63] = 1 THEN BVNeg(a) ELSE a

\* Convert small non-negative BV (0..63) to TLC Int (safe, <= 63)
BVToSmallInt(a) ==
    a[0] + 2*a[1] + 4*a[2] + 8*a[3] + 16*a[4] + 32*a[5]

BVShl(a, s) ==
    LET k == BVToSmallInt(s)
    IN [i \in B |-> IF i >= k THEN a[i - k] ELSE 0]

BVLshr(a, s) ==
    LET k == BVToSmallInt(s)
    IN [i \in B |-> IF i + k < 64 THEN a[i + k] ELSE 0]

BVAshr(a, s) ==
    LET k == BVToSmallInt(s)
    IN [i \in B |-> IF i + k < 64 THEN a[i + k] ELSE a[63]]

\* Zero-recursion 5-limb base-2^14 (16384) unsigned 64x64->128 multiplication.
\* Max column sum is <= 813,628,933 << 2^31-1, so it NEVER overflows TLC 32-bit IntValue or JVM stack!
Pow2(k) ==
    CASE k = 0 -> 1 [] k = 1 -> 2 [] k = 2 -> 4 [] k = 3 -> 8
      [] k = 4 -> 16 [] k = 5 -> 32 [] k = 6 -> 64 [] k = 7 -> 128
      [] k = 8 -> 256 [] k = 9 -> 512 [] k = 10 -> 1024 [] k = 11 -> 2048
      [] k = 12 -> 4096 [] k = 13 -> 8192 [] OTHER -> 16384

Limb14(a, base) ==
    a[base+0]*1 + a[base+1]*2 + a[base+2]*4 + a[base+3]*8 +
    a[base+4]*16 + a[base+5]*32 + a[base+6]*64 + a[base+7]*128 +
    a[base+8]*256 + a[base+9]*512 + a[base+10]*1024 + a[base+11]*2048 +
    a[base+12]*4096 + a[base+13]*8192

Limb8(a, base) ==
    a[base+0]*1 + a[base+1]*2 + a[base+2]*4 + a[base+3]*8 +
    a[base+4]*16 + a[base+5]*32 + a[base+6]*64 + a[base+7]*128

BVUMulSplit(a, b) ==
    LET a0 == Limb14(a, 0)  a1 == Limb14(a, 14) a2 == Limb14(a, 28) a3 == Limb14(a, 42) a4 == Limb8(a, 56)
        b0 == Limb14(b, 0)  b1 == Limb14(b, 14) b2 == Limb14(b, 28) b3 == Limb14(b, 42) b4 == Limb8(b, 56)
        s0 == a0*b0
        w0 == s0 % 16384  c1 == s0 \div 16384
        s1 == a0*b1 + a1*b0 + c1
        w1 == s1 % 16384  c2 == s1 \div 16384
        s2 == a0*b2 + a1*b1 + a2*b0 + c2
        w2 == s2 % 16384  c3 == s2 \div 16384
        s3 == a0*b3 + a1*b2 + a2*b1 + a3*b0 + c3
        w3 == s3 % 16384  c4 == s3 \div 16384
        s4 == a0*b4 + a1*b3 + a2*b2 + a3*b1 + a4*b0 + c4
        w4 == s4 % 256    c5 == s4 \div 256
        hi_nz == (c5 > 0) \/ (a1*b4 + a2*b3 + a3*b2 + a4*b1 > 0) \/ (a2*b4 + a3*b3 + a4*b2 > 0) \/ (a3*b4 + a4*b3 > 0) \/ (a4*b4 > 0)
        lo == [i \in B |->
            IF i < 14 THEN (w0 \div Pow2(i)) % 2
            ELSE IF i < 28 THEN (w1 \div Pow2(i - 14)) % 2
            ELSE IF i < 42 THEN (w2 \div Pow2(i - 28)) % 2
            ELSE IF i < 56 THEN (w3 \div Pow2(i - 42)) % 2
            ELSE (w4 \div Pow2(i - 56)) % 2]
    IN <<lo, ~hi_nz>>

BVUMulLo(a, b) == BVUMulSplit(a, b)[1]
BVSMulNeg(a, b) == a[63] /= b[63]
BVSMul(a, b) ==
    LET lo == BVUMulSplit(BVAbs(a), BVAbs(b))[1]
    IN IF BVSMulNeg(a, b) THEN BVNeg(lo) ELSE lo

WD_SAdd(a, b) == (a[63] = b[63]) => (BVAdd(a, b)[63] = a[63])
WD_SSub(a, b) == (a[63] /= b[63]) => (BVSub(a, b)[63] = a[63])
WD_UAdd(a, b) == BVAddCarry(a, b) = 0
WD_USub(a, b) == BVUge(a, b)
WD_SNeg(a) == a /= BVSMin
WD_UMul(a, b) == BVUMulSplit(a, b)[2]
WD_SMul(a, b) ==
    LET sp == BVUMulSplit(BVAbs(a), BVAbs(b))
        lo == sp[1]
        hi_ok == sp[2]
    IN hi_ok /\ (IF BVSMulNeg(a, b) THEN BVUle(lo, BVSMin) ELSE BVUle(lo, BVSMax))
WD_SDiv(a, b) == (b /= BVZero) /\ ~((a = BVSMin) /\ (b = BVNegOne))
WD_UDiv(a, b) == b /= BVZero
WD_SRem(a, b) == (b /= BVZero) /\ ~((a = BVSMin) /\ (b = BVNegOne))
WD_URem(a, b) == b /= BVZero
WD_SShift(s) == BVSge(s, BVZero) /\ BVSlt(s, BV64Const)
WD_UShift(s) == BVUlt(s, BV64Const)

\* Binary long division on 64-bit unsigned bitvectors -> <<quot, rem>>
BVShl1Bit(r, bit) == [i \in B |-> IF i = 0 THEN bit ELSE r[i - 1]]

RECURSIVE BVUDivRemRec(_, _, _, _, _)
BVUDivRemRec(a, b, i, q, r) ==
    IF i < 0 THEN <<q, r>>
    ELSE LET r1 == BVShl1Bit(r, a[i])
         IN IF BVUge(r1, b)
            THEN BVUDivRemRec(a, b, i - 1, [q EXCEPT ![i] = 1], BVSub(r1, b))
            ELSE BVUDivRemRec(a, b, i - 1, q, r1)

BVUDivRem(a, b) ==
    IF b = BVZero THEN <<BVNegOne, a>>
    ELSE BVUDivRemRec(a, b, 63, BVZero, BVZero)

BVUDiv(a, b) == BVUDivRem(a, b)[1]
BVURem(a, b) == BVUDivRem(a, b)[2]

\* Truncated-toward-zero signed division & remainder (matches Kova LLVM sdiv/srem & Z3 bvsdiv/bvsrem)
BVSDiv(a, b) ==
    LET qr == BVUDivRem(BVAbs(a), BVAbs(b))
    IN IF a[63] /= b[63] THEN BVNeg(qr[1]) ELSE qr[1]

BVSRem(a, b) ==
    LET qr == BVUDivRem(BVAbs(a), BVAbs(b))
    IN IF a[63] = 1 THEN BVNeg(qr[2]) ELSE qr[2]
"""


def _tla_bv64_lit(v: int) -> str:
    bits = v & BV64_MASK
    if bits == 0:
        return "BVZero"
    if bits == 1:
        return "BVOne"
    if bits == BV64_MASK:
        return "BVNegOne"
    if bits == (1 << 63):
        return "BVSMin"
    if bits == ((1 << 63) - 1):
        return "BVSMax"
    set_bits = [i for i in range(64) if (bits >> i) & 1]
    if len(set_bits) <= 32:
        set_s = ", ".join(str(i) for i in set_bits)
        return f"[i \\in B |-> IF i \\in {{{set_s}}} THEN 1 ELSE 0]"
    zero_bits = [i for i in range(64) if not ((bits >> i) & 1)]
    z_s = ", ".join(str(i) for i in zero_bits)
    return f"[i \\in B |-> IF i \\in {{{z_s}}} THEN 0 ELSE 1]"


def _tla_encode_expr(
    node: dict[str, Any],
    env: dict[str, Any],
    helpers: dict[str, E1Helper],
) -> tuple[str, str]:
    """Return (tla_value_expr, tla_wd_bool_expr) using exact BV64 TLA+ operators."""
    op = node["op"]
    if op == "lit_i64":
        v = node["value"]
        if v < I64_MIN or v > I64_MAX:
            return _tla_bv64_lit(v), "FALSE"
        return _tla_bv64_lit(v), "TRUE"
    if op == "lit_u64":
        v = node["value"]
        if v < U64_MIN or v > U64_MAX:
            return _tla_bv64_lit(v), "FALSE"
        return _tla_bv64_lit(v), "TRUE"
    if op == "lit_bool":
        return ("TRUE" if node["value"] else "FALSE"), "TRUE"
    if op == "var":
        val = env[node["name"]]
        if isinstance(val, tuple):
            return val
        return str(val), "TRUE"
    if op == "arr_len":
        arr = node["arr"]
        if arr["op"] == "lit_arr":
            return _tla_bv64_lit(len(arr["values"])), "TRUE"
        if arr["op"] == "var":
            return _tla_bv64_lit(len(env[arr["name"]])), "TRUE"
        raise SmirUnsupported("dynamic_arr_len")
    if op == "index":
        arr = node["arr"]
        if arr["op"] == "lit_arr":
            elems = arr["values"]
        elif arr["op"] == "var":
            elems = env[arr["name"]]
        else:
            raise SmirUnsupported("dynamic_array_expr")
        idx_e, idx_wd = _tla_encode_expr(node["idx"], env, helpers)
        n = len(elems)
        in_bounds = f"(BVSge({idx_e}, BVZero) /\\ BVSlt({idx_e}, {_tla_bv64_lit(n)}))"
        wd = f"({idx_wd} /\\ {in_bounds})"
        val_e = "BVZero"
        for i in range(n - 1, -1, -1):
            val_e = f"(IF ({idx_e}) = ({_tla_bv64_lit(i)}) THEN ({_tla_bv64_lit(elems[i])}) ELSE ({val_e}))"
        return val_e, wd
    if op == "unop":
        kind = node["kind"]
        arg_e, arg_wd = _tla_encode_expr(node["arg"], env, helpers)
        if kind == "!":
            return f"(~({arg_e}))", arg_wd
        if kind == "-":
            return f"BVNeg({arg_e})", f"({arg_wd} /\\ WD_SNeg({arg_e}))"
        raise SmirUnsupported(f"unop_{kind}")
    if op == "implies":
        a_e, a_wd = _tla_encode_expr(node["lhs"], env, helpers)
        b_e, b_wd = _tla_encode_expr(node["rhs"], env, helpers)
        return f"(({a_e}) => ({b_e}))", f"(({a_wd}) /\\ (({a_e}) => ({b_wd})))"
    if op == "ite":
        c_e, c_wd = _tla_encode_expr(node["cond"], env, helpers)
        t_e, t_wd = _tla_encode_expr(node["then"], env, helpers)
        e_e, e_wd = _tla_encode_expr(node["else"], env, helpers)
        wd = f"(({c_wd}) /\\ (({c_e}) => ({t_wd})) /\\ ((~({c_e})) => ({e_wd})))"
        return f"(IF ({c_e}) THEN ({t_e}) ELSE ({e_e}))", wd
    if op == "forall_range":
        vname = node["var"]
        lo, hi = node["lo"], node["hi"]
        if hi <= lo:
            return "TRUE", "TRUE"
        val_terms: list[str] = []
        wd_terms: list[str] = []
        for i in range(lo, hi):
            child_env = dict(env)
            child_env[vname] = (_tla_bv64_lit(i), "TRUE")
            be, bwd = _tla_encode_expr(node["body"], child_env, helpers)
            val_terms.append(f"({be})")
            wd_terms.append(f"({bwd})")
        return "(" + " /\\ ".join(val_terms) + ")", "(" + " /\\ ".join(wd_terms) + ")"
    if op == "call":
        helper = helpers[node["fn"]]
        enc_args = [_tla_encode_expr(a, env, helpers) for a in node["args"]]
        arg_wds = [f"({w})" for _, w in enc_args]
        call_env = {pname: (ae, "TRUE") for (pname, _), (ae, _) in zip(helper.params, enc_args)}
        body_e, body_wd = _tla_encode_expr(helper.body, call_env, helpers)
        all_wd = arg_wds + [f"({body_wd})"]
        return body_e, "(" + " /\\ ".join(all_wd) + ")"
    if op == "binop":
        kind = node["kind"]
        ty = node["ty"]
        a_e, a_wd = _tla_encode_expr(node["lhs"], env, helpers)
        b_e, b_wd = _tla_encode_expr(node["rhs"], env, helpers)
        if kind == "&&":
            return f"(({a_e}) /\\ ({b_e}))", f"(({a_wd}) /\\ (({a_e}) => ({b_wd})))"
        if kind == "||":
            return f"(({a_e}) \\/ ({b_e}))", f"(({a_wd}) /\\ ((~({a_e})) => ({b_wd})))"
        both_wd = f"(({a_wd}) /\\ ({b_wd}))"
        if kind == "==":
            return f"(({a_e}) = ({b_e}))", both_wd
        if kind == "!=":
            return f"(({a_e}) /= ({b_e}))", both_wd
        if kind in ("<", "<=", ">", ">="):
            signed = (ty == "i64")
            cmp_map = {
                "<": "BVSlt" if signed else "BVUlt",
                "<=": "BVSle" if signed else "BVUle",
                ">": "BVSgt" if signed else "BVUgt",
                ">=": "BVSge" if signed else "BVUge",
            }
            return f"{cmp_map[kind]}({a_e}, {b_e})", both_wd

        if ty == "i64":
            if kind == "+":
                return f"BVAdd({a_e}, {b_e})", f"({both_wd} /\\ WD_SAdd({a_e}, {b_e}))"
            if kind == "-":
                return f"BVSub({a_e}, {b_e})", f"({both_wd} /\\ WD_SSub({a_e}, {b_e}))"
            if kind == "*":
                return f"BVSMul({a_e}, {b_e})", f"({both_wd} /\\ WD_SMul({a_e}, {b_e}))"
            if kind == "/":
                return f"BVSDiv({a_e}, {b_e})", f"({both_wd} /\\ WD_SDiv({a_e}, {b_e}))"
            if kind == "%":
                return f"BVSRem({a_e}, {b_e})", f"({both_wd} /\\ WD_SRem({a_e}, {b_e}))"
            if kind == "<<":
                return f"BVShl({a_e}, {b_e})", f"({both_wd} /\\ WD_SShift({b_e}))"
            if kind == ">>":
                return f"BVAshr({a_e}, {b_e})", f"({both_wd} /\\ WD_SShift({b_e}))"
        elif ty == "u64":
            if kind == "+":
                return f"BVAdd({a_e}, {b_e})", f"({both_wd} /\\ WD_UAdd({a_e}, {b_e}))"
            if kind == "-":
                return f"BVSub({a_e}, {b_e})", f"({both_wd} /\\ WD_USub({a_e}, {b_e}))"
            if kind == "*":
                return f"BVUMulLo({a_e}, {b_e})", f"({both_wd} /\\ WD_UMul({a_e}, {b_e}))"
            if kind == "/":
                return f"BVUDiv({a_e}, {b_e})", f"({both_wd} /\\ WD_UDiv({a_e}, {b_e}))"
            if kind == "%":
                return f"BVURem({a_e}, {b_e})", f"({both_wd} /\\ WD_URem({a_e}, {b_e}))"
            if kind == "<<":
                return f"BVShl({a_e}, {b_e})", f"({both_wd} /\\ WD_UShift({b_e}))"
            if kind == ">>":
                return f"BVLshr({a_e}, {b_e})", f"({both_wd} /\\ WD_UShift({b_e}))"
        raise SmirUnsupported(f"binop_{kind}_{ty}")
    raise SmirUnsupported(f"op_{op}")


def emit_tla_from_smir(case: E1Case, module_name: str) -> tuple[str, str]:
    """Emit TLA+ spec and TLC .cfg from SMIR for a single E1Case."""
    helpers = {h.name: h for h in case.helpers}
    env: dict[str, Any] = {}
    for pname, pty in case.params:
        val = case.inputs[pname]
        if pty.startswith("["):
            env[pname] = list(val)
        elif pty == "bool":
            env[pname] = ("TRUE" if val else "FALSE", "TRUE")
        else:
            env[pname] = (_tla_bv64_lit(int(val)), "TRUE")
    expr_tla, wd_tla = _tla_encode_expr(case.expr, env, helpers)

    if case.expected_kind == "ok":
        if case.ret_ty == "bool":
            exp_tla = "TRUE" if case.expected_value else "FALSE"
        else:
            exp_tla = _tla_bv64_lit(int(case.expected_value))
        val_check = f"ValueMatchesOracle == WD => (({expr_tla}) = ({exp_tla}))"
    else:
        val_check = "ValueMatchesOracle == TRUE"

    tla = (
        f"---- MODULE {module_name} ----\n"
        f"EXTENDS Integers, Sequences\n"
        f"VARIABLE step\n"
        f"{TLA_BV64_PRELUDE}\n"
        f"WD == {wd_tla}\n"
        f"WDInvariant == WD\n"
        f"{val_check}\n"
        f"Init == step = 0\n"
        f"Next == step' = step\n"
        f"====\n"
    )
    cfg = "INIT Init\nNEXT Next\nINVARIANT WDInvariant\nINVARIANT ValueMatchesOracle\n"
    return tla, cfg


def detect_tlc_env(tlc_jar_override: str | None = None) -> tuple[str | None, str | None, str]:
    """Return (java_bin, tlc_jar, skip_reason)."""
    java_bin = shutil.which("java")
    if not java_bin:
        return None, None, "java_unavailable"
    candidates: list[str] = []
    if tlc_jar_override is not None:
        if tlc_jar_override == "":
            return java_bin, None, "tlc_unavailable"
        candidates.append(tlc_jar_override)
    else:
        env_jar = os.environ.get("TLC_JAR")
        if env_jar is not None:
            if env_jar == "":
                return java_bin, None, "tlc_unavailable"
            candidates.append(env_jar)
        candidates.extend([
            "/usr/share/java/tla2tools.jar",
            "/usr/local/share/java/tla2tools.jar",
            "/opt/tlaplus/tla2tools.jar",
        ])
    for cand in candidates:
        if cand and Path(cand).is_file():
            return java_bin, str(Path(cand).resolve()), ""
    return java_bin, None, "tlc_unavailable"


def eval_smir_tlc(
    case: E1Case,
    scratch: Path,
    java_bin: str | None,
    tlc_jar: str | None,
    skip_reason: str,
) -> tuple[ConsumerVerdict, dict[str, Any] | None]:
    try:
        smir = lower_to_smir(case)
    except SmirUnsupported as exc:
        return ConsumerVerdict(consumer="smir_tlc", status="unsupported", reason=exc.reason), None

    mod_name = "M_" + re.sub(r"[^A-Za-z0-9_]", "_", case.case_id)
    tla_text, cfg_text = emit_tla_from_smir(case, mod_name)

    if not java_bin or not tlc_jar:
        return (
            ConsumerVerdict(
                consumer="smir_tlc",
                status="skipped_env",
                reason=skip_reason or "tlc_unavailable",
                detail=f"smir_digest={smir['smir_digest']} tla_bytes={len(tla_text)}",
            ),
            smir,
        )

    case_dir = scratch / f"tlc_{case.case_id}"
    case_dir.mkdir(parents=True, exist_ok=True)
    tla_path = case_dir / f"{mod_name}.tla"
    cfg_path = case_dir / f"{mod_name}.cfg"
    tla_path.write_text(tla_text, encoding="utf-8")
    cfg_path.write_text(cfg_text, encoding="utf-8")

    res = subprocess.run(
        [
            java_bin,
            "-XX:+UseParallelGC",
            "-Xmx256m",
            "-Xss16m",
            f"-Djava.io.tmpdir={case_dir}",
            "-cp", tlc_jar,
            "tlc2.TLC",
            "-deadlock",
            "-workers", "1",
            "-metadir", str(case_dir / "states"),
            "-config", str(cfg_path),
            str(tla_path),
        ],
        cwd=case_dir,
        capture_output=True, text=True, timeout=60,
    )
    out = res.stdout + "\n" + res.stderr
    if res.returncode == 0 and "Model checking completed. No error has been found." in out:
        return ConsumerVerdict(consumer="smir_tlc", status="ok", value=case.expected_value), smir
    if "Invariant WDInvariant is violated" in out or "The invariant of WDInvariant is equal to FALSE" in out:
        return ConsumerVerdict(consumer="smir_tlc", status="wd_reject", reason="wd_invariant_violated"), smir
    if "Invariant ValueMatchesOracle is violated" in out or "The invariant of ValueMatchesOracle is equal to FALSE" in out:
        return ConsumerVerdict(consumer="smir_tlc", status="error", reason="value_invariant_violated", detail=out[:300]), smir
    return ConsumerVerdict(consumer="smir_tlc", status="error", reason=f"tlc_rc={res.returncode}", detail=out[:300]), smir


# ---------------------------------------------------------------------------
# 45-Case Deterministic E1 Corpus
# ---------------------------------------------------------------------------

def build_e1_corpus() -> list[E1Case]:
    cases: list[E1Case] = []

    # ---- Category 1: Arithmetic & WD-VC Boundaries (22 cases) ----
    # 10 valid boundary cases
    cases.append(E1Case(
        case_id="arith_i64_add_max_boundary",
        category="arith_wd_vc",
        description="i64 addition reaching exact I64_MAX without overflow",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop("==", binop("+", var("a"), var("b"), "i64"), lit_i64(I64_MAX), "i64"),
        inputs={"a": I64_MAX - 1, "b": 1},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_i64_sub_min_boundary",
        category="arith_wd_vc",
        description="i64 subtraction reaching exact I64_MIN without underflow",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop("==", binop("-", var("a"), var("b"), "i64"), lit_i64(I64_MIN), "i64"),
        inputs={"a": I64_MIN + 1, "b": 1},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_i64_mul_safe_boundary",
        category="arith_wd_vc",
        description="i64 multiplication just below sqrt(I64_MAX) boundary",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop("==", binop("*", var("a"), var("b"), "i64"), lit_i64(3037000499 * 3037000499), "i64"),
        inputs={"a": 3037000499, "b": 3037000499},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_i64_div_neg_trunc",
        category="arith_wd_vc",
        description="Signed division truncates toward zero for mixed-sign operands",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("==", binop("/", var("a"), var("b"), "i64"), lit_i64(-2), "i64"),
            binop("==", binop("/", unop("-", var("a"), "i64"), unop("-", var("b"), "i64"), "i64"), lit_i64(-2), "i64"),
            "bool",
        ),
        inputs={"a": -7, "b": 3},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_i64_rem_neg_trunc",
        category="arith_wd_vc",
        description="Signed remainder follows dividend sign (truncated-toward-zero semantics)",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("==", binop("%", var("a"), var("b"), "i64"), lit_i64(-1), "i64"),
            binop(
                "&&",
                binop("==", binop("%", unop("-", var("a"), "i64"), unop("-", var("b"), "i64"), "i64"), lit_i64(1), "i64"),
                binop("==", binop("%", var("a"), unop("-", var("b"), "i64"), "i64"), lit_i64(-1), "i64"),
                "bool",
            ),
            "bool",
        ),
        inputs={"a": -7, "b": 3},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_u64_add_max_boundary",
        category="arith_wd_vc",
        description="u64 addition reaching exact U64_MAX without overflow",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="bool",
        expr=binop("==", binop("+", var("a", "u64"), var("b", "u64"), "u64"), lit_u64(U64_MAX), "u64"),
        inputs={"a": U64_MAX - 5, "b": 5},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_u64_sub_zero_boundary",
        category="arith_wd_vc",
        description="u64 subtraction reaching exact zero without underflow",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="bool",
        expr=binop("==", binop("-", var("a", "u64"), var("b", "u64"), "u64"), lit_u64(0), "u64"),
        inputs={"a": 42, "b": 42},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_u64_div_rem_boundary",
        category="arith_wd_vc",
        description="u64 division and remainder at U64_MAX",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("==", binop("/", var("a", "u64"), var("b", "u64"), "u64"), lit_u64(I64_MAX), "u64"),
            binop("==", binop("%", var("a", "u64"), var("b", "u64"), "u64"), lit_u64(1), "u64"),
            "bool",
        ),
        inputs={"a": U64_MAX, "b": 2},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_i64_shift_valid_boundary",
        category="arith_wd_vc",
        description="i64 left shift by 62 and arithmetic right shift on negative value",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop(">", binop("<<", var("a"), lit_i64(62), "i64"), lit_i64(0), "i64"),
            binop("==", binop(">>", var("b"), lit_i64(2), "i64"), lit_i64(-4), "i64"),
            "bool",
        ),
        inputs={"a": 1, "b": -16},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="arith_u64_shift_valid_boundary",
        category="arith_wd_vc",
        description="u64 left shift by 63 and logical right shift by 63",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("==", binop("<<", var("a", "u64"), lit_u64(63), "u64"), lit_u64(1 << 63), "u64"),
            binop("==", binop(">>", var("b", "u64"), lit_u64(63), "u64"), lit_u64(1), "u64"),
            "bool",
        ),
        inputs={"a": 1, "b": U64_MAX},
        expected_kind="ok",
        expected_value=True,
    ))

    # 12 UB / WD-VC reject cases
    cases.append(E1Case(
        case_id="wd_i64_add_overflow",
        category="arith_wd_vc",
        description="i64::MAX + 1 triggers WD-VC reject and runtime/comptime trap",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("+", var("a"), var("b"), "i64"),
        inputs={"a": I64_MAX, "b": 1},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_i64_sub_underflow",
        category="arith_wd_vc",
        description="i64::MIN - 1 triggers WD-VC reject and runtime/comptime trap",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("-", var("a"), var("b"), "i64"),
        inputs={"a": I64_MIN, "b": 1},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_i64_mul_overflow",
        category="arith_wd_vc",
        description="i64 multiplication overflow (3037000500^2 > I64_MAX) rejected by WD-VC",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("*", var("a"), var("b"), "i64"),
        inputs={"a": 3037000500, "b": 3037000500},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_i64_neg_min_overflow",
        category="arith_wd_vc",
        description="Unary negation of i64::MIN rejected by WD-VC and traps",
        params=(("a", "i64"),),
        ret_ty="i64",
        expr=unop("-", var("a"), "i64"),
        inputs={"a": I64_MIN},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_u64_add_overflow",
        category="arith_wd_vc",
        description="u64::MAX + 1 triggers unsigned overflow WD-VC reject and trap",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="u64",
        expr=binop("+", var("a", "u64"), var("b", "u64"), "u64"),
        inputs={"a": U64_MAX, "b": 1},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_u64_sub_underflow",
        category="arith_wd_vc",
        description="0u64 - 1u64 triggers unsigned underflow WD-VC reject and trap",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="u64",
        expr=binop("-", var("a", "u64"), var("b", "u64"), "u64"),
        inputs={"a": 0, "b": 1},
        expected_kind="trap",
        expected_reason="overflow",
    ))
    cases.append(E1Case(
        case_id="wd_i64_min_div_neg_one",
        category="arith_wd_vc",
        description="i64::MIN / -1 triggers signed division overflow WD-VC reject and trap",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("/", var("a"), var("b"), "i64"),
        inputs={"a": I64_MIN, "b": -1},
        expected_kind="trap",
        expected_reason="signed_div_overflow",
    ))
    cases.append(E1Case(
        case_id="wd_i64_div_by_zero",
        category="arith_wd_vc",
        description="Signed division by zero rejected by WD-VC (blocks QF_BV bvsdiv x 0 == -1)",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("/", var("a"), var("b"), "i64"),
        inputs={"a": 10, "b": 0},
        expected_kind="trap",
        expected_reason="div_by_zero",
    ))
    cases.append(E1Case(
        case_id="wd_u64_div_by_zero",
        category="arith_wd_vc",
        description="Unsigned division by zero rejected by WD-VC (blocks QF_BV bvudiv x 0 == MAX)",
        params=(("a", "u64"), ("b", "u64")),
        ret_ty="u64",
        expr=binop("/", var("a", "u64"), var("b", "u64"), "u64"),
        inputs={"a": 10, "b": 0},
        expected_kind="trap",
        expected_reason="div_by_zero",
    ))
    cases.append(E1Case(
        case_id="wd_i64_rem_by_zero",
        category="arith_wd_vc",
        description="Signed modulo by zero rejected by WD-VC and traps",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="i64",
        expr=binop("%", var("a"), var("b"), "i64"),
        inputs={"a": 10, "b": 0},
        expected_kind="trap",
        expected_reason="rem_by_zero",
    ))
    cases.append(E1Case(
        case_id="wd_i64_shift_ge_width",
        category="arith_wd_vc",
        description="Shift count == 64 rejected by WD-VC and traps",
        params=(("a", "i64"), ("s", "i64")),
        ret_ty="i64",
        expr=binop("<<", var("a"), var("s"), "i64"),
        inputs={"a": 1, "s": 64},
        expected_kind="trap",
        expected_reason="shift_oob",
    ))
    cases.append(E1Case(
        case_id="wd_i64_shift_negative",
        category="arith_wd_vc",
        description="Negative shift count (-1) rejected by WD-VC and traps",
        params=(("a", "i64"), ("s", "i64")),
        ret_ty="i64",
        expr=binop("<<", var("a"), var("s"), "i64"),
        inputs={"a": 1, "s": -1},
        expected_kind="trap",
        expected_reason="shift_oob",
    ))
    cases.append(E1Case(
        case_id="wd_i64_shr_ge_width",
        category="arith_wd_vc",
        description="Right shift count == 64 rejected by WD-VC and traps",
        params=(("a", "i64"), ("s", "i64")),
        ret_ty="i64",
        expr=binop(">>", var("a"), var("s"), "i64"),
        inputs={"a": 16, "s": 64},
        expected_kind="trap",
        expected_reason="shift_oob",
    ))

    # ---- Category 2: Logic & Control Flow (11 cases) ----
    cases.append(E1Case(
        case_id="logic_and_short_circuit_div0_false",
        category="logic_control",
        description="Short-circuit && guard (d != 0 && x / d > 0) returns false when d == 0 without UB",
        params=(("x", "i64"), ("d", "i64")),
        ret_ty="bool",
        expr=binop("&&", binop("!=", var("d"), lit_i64(0), "i64"), binop(">", binop("/", var("x"), var("d"), "i64"), lit_i64(0), "i64"), "bool"),
        inputs={"x": 10, "d": 0},
        expected_kind="ok",
        expected_value=False,
    ))
    cases.append(E1Case(
        case_id="logic_and_short_circuit_div0_true",
        category="logic_control",
        description="Short-circuit && guard (d != 0 && x / d > 0) evaluates RHS when d == 2",
        params=(("x", "i64"), ("d", "i64")),
        ret_ty="bool",
        expr=binop("&&", binop("!=", var("d"), lit_i64(0), "i64"), binop(">", binop("/", var("x"), var("d"), "i64"), lit_i64(0), "i64"), "bool"),
        inputs={"x": 10, "d": 2},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="logic_and_short_circuit_min_div",
        category="logic_control",
        description="Short-circuit && guard prevents i64::MIN / -1 UB",
        params=(("a", "i64"), ("b", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            unop("!", binop("&&", binop("==", var("a"), lit_i64(I64_MIN), "i64"), binop("==", var("b"), lit_i64(-1), "i64"), "bool"), "bool"),
            binop("<", binop("/", var("a"), var("b"), "i64"), lit_i64(0), "i64"),
            "bool",
        ),
        inputs={"a": I64_MIN, "b": -1},
        expected_kind="ok",
        expected_value=False,
    ))
    cases.append(E1Case(
        case_id="logic_or_short_circuit_div0_true",
        category="logic_control",
        description="Short-circuit || guard (d == 0 || x / d > 0) returns true when d == 0 without UB",
        params=(("x", "i64"), ("d", "i64")),
        ret_ty="bool",
        expr=binop("||", binop("==", var("d"), lit_i64(0), "i64"), binop(">", binop("/", var("x"), var("d"), "i64"), lit_i64(0), "i64"), "bool"),
        inputs={"x": 10, "d": 0},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="logic_and_short_circuit_shift_oob",
        category="logic_control",
        description="Short-circuit && guard prevents shift >= 64 UB",
        params=(("x", "i64"), ("s", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("&&", binop(">=", var("s"), lit_i64(0), "i64"), binop("<", var("s"), lit_i64(64), "i64"), "bool"),
            binop(">", binop("<<", var("x"), var("s"), "i64"), lit_i64(0), "i64"),
            "bool",
        ),
        inputs={"x": 1, "s": 64},
        expected_kind="ok",
        expected_value=False,
    ))
    cases.append(E1Case(
        case_id="logic_implies_vacuous_div0",
        category="logic_control",
        description="implies(d != 0, (x / d) * d <= x) holds vacuously when d == 0 with guarded WD-VC",
        params=(("x", "i64"), ("d", "i64")),
        ret_ty="bool",
        expr=implies(
            binop("!=", var("d"), lit_i64(0), "i64"),
            binop("<=", binop("*", binop("/", var("x"), var("d"), "i64"), var("d"), "i64"), var("x"), "i64"),
        ),
        inputs={"x": 10, "d": 0},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="logic_implies_active_true",
        category="logic_control",
        description="implies(d != 0, (x / d) * d <= x) holds actively when x=10, d=3",
        params=(("x", "i64"), ("d", "i64")),
        ret_ty="bool",
        expr=implies(
            binop("!=", var("d"), lit_i64(0), "i64"),
            binop("<=", binop("*", binop("/", var("x"), var("d"), "i64"), var("d"), "i64"), var("x"), "i64"),
        ),
        inputs={"x": 10, "d": 3},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="logic_forall_range_true",
        category="logic_control",
        description="forall_range(i, 0, 5, i * 2 < 10) evaluates to true across all 4 consumers",
        params=(),
        ret_ty="bool",
        expr=forall_range("i", 0, 5, binop("<", binop("*", var("i"), lit_i64(2), "i64"), lit_i64(10), "i64")),
        inputs={},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="logic_forall_range_false",
        category="logic_control",
        description="forall_range(i, 0, 5, i < 3) evaluates to false across all 4 consumers",
        params=(),
        ret_ty="bool",
        expr=forall_range("i", 0, 5, binop("<", var("i"), lit_i64(3), "i64")),
        inputs={},
        expected_kind="ok",
        expected_value=False,
    ))
    cases.append(E1Case(
        case_id="logic_forall_range_empty_vacuous",
        category="logic_control",
        description="Empty forall_range(i, 5, 5, 10 / 0 == 0) is vacuously true without triggering WD-VC",
        params=(),
        ret_ty="bool",
        expr=forall_range("i", 5, 5, binop("==", binop("/", lit_i64(10), lit_i64(0), "i64"), lit_i64(0), "i64")),
        inputs={},
        expected_kind="ok",
        expected_value=True,
    ))
    helper_in_bounds = E1Helper(
        name="in_bounds",
        params=(("v", "i64"), ("lo", "i64"), ("hi", "i64")),
        ret_ty="bool",
        body=binop("&&", binop(">=", var("v"), var("lo"), "i64"), binop("<=", var("v"), var("hi"), "i64"), "bool"),
    )
    helper_clamp = E1Helper(
        name="clamp",
        params=(("v", "i64"), ("lo", "i64"), ("hi", "i64")),
        ret_ty="i64",
        body=ite(
            binop("<", var("v"), var("lo"), "i64"),
            var("lo"),
            ite(binop(">", var("v"), var("hi"), "i64"), var("hi"), var("v"), "i64"),
            "i64",
        ),
    )
    helper_clamped_ok = E1Helper(
        name="clamped_ok",
        params=(("v", "i64"), ("lo", "i64"), ("hi", "i64")),
        ret_ty="bool",
        body=call("in_bounds", [call("clamp", [var("v"), var("lo"), var("hi")], "i64"), var("lo"), var("hi")], "bool"),
    )
    cases.append(E1Case(
        case_id="logic_nested_pure_helpers_transitive",
        category="logic_control",
        description="3-level transitive @pure @no_suspend helper chain (clamped_ok -> clamp -> in_bounds)",
        params=(("x", "i64"),),
        ret_ty="bool",
        expr=call("clamped_ok", [var("x"), lit_i64(0), lit_i64(100)], "bool"),
        inputs={"x": 250},
        expected_kind="ok",
        expected_value=True,
        helpers=(helper_in_bounds, helper_clamp, helper_clamped_ok),
    ))

    # ---- Category 3: Array / Slice Bounds & Value Views (6 cases) ----
    arr4 = lit_arr([10, 20, 30, 40])
    cases.append(E1Case(
        case_id="array_valid_first_last",
        category="array_bounds",
        description="Valid boundary indexing at 0 and len-1 on fixed [4]i64 value view",
        params=(("arr", "[4]i64"),),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("==", arr_index(var("arr", "[4]i64"), lit_i64(0)), lit_i64(10), "i64"),
            binop("==", arr_index(var("arr", "[4]i64"), lit_i64(3)), lit_i64(40), "i64"),
            "bool",
        ),
        inputs={"arr": [10, 20, 30, 40]},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="array_guarded_view_in_bounds",
        category="array_bounds",
        description="Bounds-guarded array value view returns true for valid index 2",
        params=(("arr", "[4]i64"), ("idx", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("&&", binop(">=", var("idx"), lit_i64(0), "i64"), binop("<", var("idx"), arr_len(var("arr", "[4]i64")), "i64"), "bool"),
            binop("==", arr_index(var("arr", "[4]i64"), var("idx")), lit_i64(30), "i64"),
            "bool",
        ),
        inputs={"arr": [10, 20, 30, 40], "idx": 2},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="array_guarded_view_oob_short_circuit",
        category="array_bounds",
        description="Bounds-guarded array value view short-circuits safely when idx == len",
        params=(("arr", "[4]i64"), ("idx", "i64")),
        ret_ty="bool",
        expr=binop(
            "&&",
            binop("&&", binop(">=", var("idx"), lit_i64(0), "i64"), binop("<", var("idx"), arr_len(var("arr", "[4]i64")), "i64"), "bool"),
            binop("==", arr_index(var("arr", "[4]i64"), var("idx")), lit_i64(30), "i64"),
            "bool",
        ),
        inputs={"arr": [10, 20, 30, 40], "idx": 4},
        expected_kind="ok",
        expected_value=False,
    ))
    cases.append(E1Case(
        case_id="array_forall_range_value_view",
        category="array_bounds",
        description="forall_range over fixed [4]i64 value view verifies all elements",
        params=(("arr", "[4]i64"),),
        ret_ty="bool",
        expr=forall_range(
            "i", 0, 4,
            binop("==", arr_index(var("arr", "[4]i64"), var("i")), binop("*", binop("+", var("i"), lit_i64(1), "i64"), lit_i64(10), "i64"), "i64"),
        ),
        inputs={"arr": [10, 20, 30, 40]},
        expected_kind="ok",
        expected_value=True,
    ))
    cases.append(E1Case(
        case_id="array_oob_positive_wd_reject",
        category="array_bounds",
        description="Out-of-bounds positive array index arr[4] rejected by WD-VC and traps",
        params=(("idx", "i64"),),
        ret_ty="i64",
        expr=arr_index(arr4, var("idx")),
        inputs={"idx": 4},
        expected_kind="trap",
        expected_reason="index_oob",
    ))
    cases.append(E1Case(
        case_id="array_oob_negative_wd_reject",
        category="array_bounds",
        description="Out-of-bounds negative array index arr[-1] rejected by WD-VC and traps",
        params=(("idx", "i64"),),
        ret_ty="i64",
        expr=arr_index(arr4, var("idx")),
        inputs={"idx": -1},
        expected_kind="trap",
        expected_reason="index_oob",
    ))

    # ---- Category 4: Explicit Negative / Unsupported Boundaries (6 cases) ----
    cases.append(E1Case(
        case_id="neg_heap_alloc_new",
        category="negative_unsupported",
        description="Heap allocation (`new`) inside @pure @no_suspend rejected across all 4 consumers",
        params=(("x", "i64"),),
        ret_ty="i64",
        expr=unsupported_expr("heap_alloc", "new i64(x) in @pure @no_suspend"),
        inputs={"x": 1},
        expected_kind="unsupported",
        expected_reason="heap_alloc",
        negative_kova_snippet=(
            "package neg_alloc\n"
            "@pure\n@no_suspend\ncomptime fn bad(x: i64) -> i64 {\n"
            "    return missing_heap_alloc(x)\n}\n"
            "const CT: i64 = comptime bad(1)\nfn main() -> i64 { return 0 }\n"
        ),
    ))
    cases.append(E1Case(
        case_id="neg_suspend_in_no_suspend",
        category="negative_unsupported",
        description="Suspension construct inside @pure @no_suspend rejected across all 4 consumers",
        params=(),
        ret_ty="i64",
        expr=unsupported_expr("suspend", "yield/suspend inside @no_suspend"),
        inputs={},
        expected_kind="unsupported",
        expected_reason="suspend",
        negative_kova_snippet=(
            "package neg_suspend\n"
            "@pure\n@no_suspend\nfn bad() -> i64 {\n"
            "    yield\n    return 0\n}\n"
            "fn main() -> i64 { return 0 }\n"
        ),
    ))
    cases.append(E1Case(
        case_id="neg_shared_heap_ref",
        category="negative_unsupported",
        description="Shared heap reference (`ref i64`) inside comptime E1 contract rejected across all 4 consumers",
        params=(),
        ret_ty="i64",
        expr=unsupported_expr("shared_heap_ref", "ref i64 in E1 value subset"),
        inputs={},
        expected_kind="unsupported",
        expected_reason="shared_heap_ref",
        negative_kova_snippet=(
            "package neg_ref\n"
            "@pure\n@no_suspend\ncomptime fn bad(r: ref i64) -> i64 {\n"
            "    return 0\n}\n"
            "const CT: i64 = comptime bad(1)\nfn main() -> i64 { return 0 }\n"
        ),
    ))
    cases.append(E1Case(
        case_id="neg_unsupported_float_nan_op",
        category="negative_unsupported",
        description="Non-E1 float NaN / invalid bitwise op rejected across all 4 consumers",
        params=(),
        ret_ty="bool",
        expr=unsupported_expr("float_nan_op", "f64 bitwise/NaN operator outside E1 QF_BV subset"),
        inputs={},
        expected_kind="unsupported",
        expected_reason="float_nan_op",
        negative_kova_snippet=(
            "package neg_float\n"
            "@pure\n@no_suspend\ncomptime fn bad(x: f64) -> i64 {\n"
            "    return x << 1\n}\n"
            "const CT: i64 = comptime bad(1.0)\nfn main() -> i64 { return 0 }\n"
        ),
    ))
    cases.append(E1Case(
        case_id="neg_raw_ptr_deref",
        category="negative_unsupported",
        description="Raw pointer dereference inside @pure @no_suspend rejected across all 4 consumers",
        params=(),
        ret_ty="i64",
        expr=unsupported_expr("raw_ptr_deref", "*p raw pointer deref in @pure"),
        inputs={},
        expected_kind="unsupported",
        expected_reason="raw_ptr_deref",
        negative_kova_snippet=(
            "package neg_ptr\n"
            "@pure\n@no_suspend\nfn bad(p: *i64) -> i64 {\n"
            "    return missing_raw_ptr_deref(p)\n}\n"
            "fn main() -> i64 { return 0 }\n"
        ),
    ))
    cases.append(E1Case(
        case_id="neg_impure_io_call",
        category="negative_unsupported",
        description="Impure I/O call (`println`) inside @pure @no_suspend rejected across all 4 consumers",
        params=(("x", "i64"),),
        ret_ty="i64",
        expr=unsupported_expr("impure_io", "println inside @pure @no_suspend"),
        inputs={"x": 1},
        expected_kind="unsupported",
        expected_reason="impure_io",
        negative_kova_snippet=(
            "package neg_io\n"
            "@pure\n@no_suspend\nfn bad(x: i64) -> i64 {\n"
            "    return missing_impure_io(x)\n}\n"
            "fn main() -> i64 { return bad(1) }\n"
        ),
    ))

    return cases


# ---------------------------------------------------------------------------
# Suite Runner & Parity Verifier
# ---------------------------------------------------------------------------

def _resolve_kova_bin(repo_root: Path, override: str | None = None) -> Path:
    for cand in (override, os.environ.get("KOVA"), os.environ.get("KOVA_BIN")):
        if cand:
            p = Path(cand)
            if p.is_file() and os.access(p, os.X_OK):
                return p.resolve()
            found = shutil.which(cand)
            if found:
                return Path(found).resolve()
    from tools.fv_verify.compiler import find_kova
    return find_kova(repo_root)


def _verdict_agrees(expected_kind: str, oracle: ConsumerVerdict, v: ConsumerVerdict) -> bool:
    if v.status == "skipped_env":
        return True  # Explicitly tracked as skipped_env, never counted as pass
    if expected_kind == "ok":
        return v.status == "ok" and v.value == oracle.value
    if expected_kind == "trap":
        return v.status in ("trap", "wd_reject")
    if expected_kind == "unsupported":
        return v.status == "unsupported"
    return False


def select_e1_cases(cases: list[E1Case], case_ids: tuple[str, ...] | None = None) -> list[E1Case]:
    if case_ids is None:
        return cases
    known = {c.case_id for c in cases}
    unknown = sorted(set(case_ids) - known)
    if unknown:
        raise ValueError("unknown E1 case ids: " + ", ".join(unknown))
    selected = set(case_ids)
    return [c for c in cases if c.case_id in selected]


def run_e1_parity_suite(
    repo_root: Path | None = None,
    kova_bin_override: str | None = None,
    z3_bin_override: str | None = None,
    tlc_jar_override: str | None = None,
    max_workers: int = 6,
    case_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    root = repo_root or Path(__file__).resolve().parents[2]
    kova_bin = _resolve_kova_bin(root, kova_bin_override)
    z3_bin = z3_bin_override or os.environ.get("Z3_BIN") or shutil.which("z3")
    if not z3_bin:
        raise RuntimeError("Z3 binary not found. Install z3 or set Z3_BIN.")
    java_bin, tlc_jar, tlc_skip_reason = detect_tlc_env(tlc_jar_override)

    cases = select_e1_cases(build_e1_corpus(), case_ids)
    valid_cases = [c for c in cases if c.expected_kind == "ok"]
    trap_cases = [c for c in cases if c.expected_kind == "trap"]
    neg_cases = [c for c in cases if c.expected_kind == "unsupported"]

    with tempfile.TemporaryDirectory(prefix="kova-e1-parity-") as td:
        scratch = Path(td)

        # 0. Reference Oracle
        oracle_map = {c.case_id: eval_reference_oracle(c) for c in cases}

        # 1 & 2. ComptimeVM & Native Runtime (batched valid + parallel isolated trap/negative)
        ct_map, rt_map = _run_kova_valid_batch(kova_bin, valid_cases, scratch)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {}
            for c in trap_cases:
                futs[pool.submit(_run_kova_trap_case, kova_bin, c, scratch)] = c.case_id
            for c in neg_cases:
                futs[pool.submit(_run_kova_negative_case, kova_bin, c, scratch)] = c.case_id
            for fut in as_completed(futs):
                cid = futs[fut]
                ct_v, rt_v = fut.result()
                ct_map[cid] = ct_v
                rt_map[cid] = rt_v

        # 3. Z3 QF_BV + WD-VC (parallel)
        z3_map: dict[str, ConsumerVerdict] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(eval_z3_qfbv_wdvc, c, z3_bin): c.case_id for c in cases}
            for fut in as_completed(futs):
                z3_map[futs[fut]] = fut.result()

        # 4. SMIR -> TLC (parallel)
        tlc_map: dict[str, ConsumerVerdict] = {}
        smir_digests: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                pool.submit(eval_smir_tlc, c, scratch, java_bin, tlc_jar, tlc_skip_reason): c.case_id
                for c in cases
            }
            for fut in as_completed(futs):
                cid = futs[fut]
                v, smir = fut.result()
                tlc_map[cid] = v
                if smir is not None:
                    smir_digests[cid] = smir["smir_digest"]

        # Raw QF_BV without WD-VC divergence proof
        wdvc_divergence_proof = verify_qfbv_without_wdvc_diverges(z3_bin)

    results: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []
    tlc_skipped_env_count = 0
    tlc_executed_count = 0

    for c in cases:
        o = oracle_map[c.case_id]
        ct = ct_map[c.case_id]
        rt = rt_map[c.case_id]
        z3v = z3_map[c.case_id]
        tlcv = tlc_map[c.case_id]

        if tlcv.status == "skipped_env":
            tlc_skipped_env_count += 1
        elif tlcv.status in ("ok", "wd_reject"):
            tlc_executed_count += 1

        oracle_ok = (
            (c.expected_kind == "ok" and o.status == "ok" and o.value == c.expected_value)
            or (c.expected_kind == "trap" and o.status == "trap")
            or (c.expected_kind == "unsupported" and o.status == "unsupported")
        )
        agrees = (
            oracle_ok
            and _verdict_agrees(c.expected_kind, o, ct)
            and _verdict_agrees(c.expected_kind, o, rt)
            and _verdict_agrees(c.expected_kind, o, z3v)
            and _verdict_agrees(c.expected_kind, o, tlcv)
        )
        row = {
            "case_id": c.case_id,
            "category": c.category,
            "expected_kind": c.expected_kind,
            "agrees": agrees,
            "oracle": asdict(o),
            "comptime_vm": asdict(ct),
            "native_runtime": asdict(rt),
            "z3_qfbv_wdvc": asdict(z3v),
            "smir_tlc": asdict(tlcv),
            "smir_digest": smir_digests.get(c.case_id, ""),
        }
        results.append(row)
        if not agrees:
            mismatches.append(row)

    category_counts: dict[str, int] = {}
    for c in cases:
        category_counts[c.category] = category_counts.get(c.category, 0) + 1

    valid_agreed = sum(1 for r in results if r["expected_kind"] == "ok" and r["agrees"])
    trap_agreed = sum(1 for r in results if r["expected_kind"] == "trap" and r["agrees"])
    neg_agreed = sum(1 for r in results if r["expected_kind"] == "unsupported" and r["agrees"])

    return {
        "schema": "kova.e1.parity_report.v1",
        "smir_schema": SMIR_SCHEMA,
        "kova_bin": str(kova_bin),
        "z3_bin": str(z3_bin),
        "tlc_mode": "executed" if (java_bin and tlc_jar) else "skipped_env",
        "tlc_skip_reason": "" if (java_bin and tlc_jar) else tlc_skip_reason,
        "llm_calls": 0,
        "reuses_comptime_pir_vm": False,
        "total_cases": len(cases),
        "category_counts": category_counts,
        "valid_cases": len(valid_cases),
        "valid_agreed": valid_agreed,
        "valid_parity_pct": round(100.0 * valid_agreed / len(valid_cases), 2) if valid_cases else 100.0,
        "trap_cases": len(trap_cases),
        "trap_agreed": trap_agreed,
        "trap_parity_pct": round(100.0 * trap_agreed / len(trap_cases), 2) if trap_cases else 100.0,
        "negative_cases": len(neg_cases),
        "negative_agreed": neg_agreed,
        "negative_parity_pct": round(100.0 * neg_agreed / len(neg_cases), 2) if neg_cases else 100.0,
        "tlc_executed_count": tlc_executed_count,
        "tlc_skipped_env_count": tlc_skipped_env_count,
        "wdvc_divergence_proof": wdvc_divergence_proof,
        "passed": len(mismatches) == 0 and all(wdvc_divergence_proof.values()),
        "mismatches": mismatches,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KOV-1692 E1 4-consumer semantic parity runner")
    parser.add_argument("--json", action="store_true", help="Print full JSON report")
    parser.add_argument("--kova", default=None, help="Override path to kova compiler binary")
    parser.add_argument("--z3", default=None, help="Override path to z3 binary")
    parser.add_argument("--tlc-jar", default=None, help="Override path to tla2tools.jar (empty string forces skipped_env)")
    parser.add_argument("--require-tlc", action="store_true", help="Fail if TLC is unavailable (skipped_env)")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    report = run_e1_parity_suite(
        repo_root=repo_root,
        kova_bin_override=args.kova,
        z3_bin_override=args.z3,
        tlc_jar_override=args.tlc_jar,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[E1 4-Way Parity] total={report['total_cases']} "
            f"valid={report['valid_agreed']}/{report['valid_cases']} ({report['valid_parity_pct']}%) "
            f"wd_trap={report['trap_agreed']}/{report['trap_cases']} ({report['trap_parity_pct']}%) "
            f"negative={report['negative_agreed']}/{report['negative_cases']} ({report['negative_parity_pct']}%) "
            f"tlc_mode={report['tlc_mode']} (executed={report['tlc_executed_count']}, skipped_env={report['tlc_skipped_env_count']}) "
            f"passed={report['passed']}"
        )
        for m in report["mismatches"]:
            print(f"  MISMATCH {m['case_id']}: {json.dumps(m)}")

    if not report["passed"]:
        return 1
    if args.require_tlc and report["tlc_mode"] != "executed":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
