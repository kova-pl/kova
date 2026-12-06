#!/usr/bin/env python3
"""FV3-06 (KOV-910): `@trusted` FFI Boundary -> `rt.obs` `<= 32`-Insn Scalar Probe Compiler.

1. Compiles `@trusted` extern/FFI scalar contracts (`@requires` / `@ensures` range & relation guards)
   into deterministic, loop-free `rt.obs` bytecode (`<= 32` instructions, `0` backward branches, `0` allocs).
2. Rejects oversized (`> 32` insns) or cyclic probe programs at compile time.
3. Prunes `kernel_checked` static invariants from `rt.obs` runtime checks while retaining `@trusted` boundary probes.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

MAX_OBS_INSNS = 32

OPCODES = {
    "LOAD_ARG": 0x01,
    "PUSH_IMM": 0x02,
    "CMP_GE": 0x10,
    "CMP_LE": 0x11,
    "CMP_EQ": 0x12,
    "CMP_NE": 0x13,
    "BOOL_AND": 0x20,
}


def compile_trusted_contract_to_obs_probe(
    fn_name: str,
    params: list[str],
    contract_expr: str,
    *,
    inject_backward_jump: bool = False,
) -> dict[str, Any]:
    """Compile conjuncts like `x >= 0 && x <= 4096 && fd >= 0` into `<= 32` `rt.obs` scalar probe ops."""
    param_idx = {p: idx for idx, p in enumerate(params)}
    conjuncts = [c.strip() for c in contract_expr.split("&&") if c.strip()]
    insns: list[tuple[str, int | None]] = []

    for idx_c, atom in enumerate(conjuncts):
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|==|!=)\s*(-?\d+)$", atom)
        if not m:
            return {"accepted": False, "reason": f"unsupported_probe_atom:{atom}"}
        var_name, op_str, imm_str = m.group(1), m.group(2), int(m.group(3))
        if var_name not in param_idx:
            return {"accepted": False, "reason": f"unknown_param:{var_name}"}
        insns.append(("LOAD_ARG", param_idx[var_name]))
        insns.append(("PUSH_IMM", imm_str))
        op_map = {">=": "CMP_GE", "<=": "CMP_LE", "==": "CMP_EQ", "!=": "CMP_NE"}
        insns.append((op_map[op_str], None))
        if idx_c > 0:
            insns.append(("BOOL_AND", None))

    if inject_backward_jump:
        insns.append(("JMP_BACK", -2))

    has_back_edge = any(op == "JMP_BACK" or (arg is not None and op.startswith("JMP") and arg <= 0) for op, arg in insns)
    if has_back_edge:
        return {"accepted": False, "reason": "rejected_backward_branch_in_obs_probe", "insn_count": len(insns)}
    if len(insns) == 0 or len(insns) > MAX_OBS_INSNS:
        return {"accepted": False, "reason": f"exceeded_32_insn_wcet_budget:{len(insns)}", "insn_count": len(insns)}

    # Z3 equivalence check between source contract expression and compiled stack probe interpreter
    ctx = z3.Context()
    zvars = {p: z3.Int(p, ctx) for p in params}
    stk: list[z3.ArithRef] = []
    for op, arg in insns:
        if op == "LOAD_ARG":
            assert arg is not None
            stk.append(zvars[params[arg]])
        elif op == "PUSH_IMM":
            assert arg is not None
            stk.append(z3.IntVal(arg, ctx))
        elif op in ("CMP_GE", "CMP_LE", "CMP_EQ", "CMP_NE"):
            rhs = stk.pop()
            lhs = stk.pop()
            cond = (
                lhs >= rhs
                if op == "CMP_GE"
                else lhs <= rhs
                if op == "CMP_LE"
                else lhs == rhs
                if op == "CMP_EQ"
                else lhs != rhs
            )
            stk.append(z3.If(cond, z3.IntVal(1, ctx), z3.IntVal(0, ctx)))
        elif op == "BOOL_AND":
            b = stk.pop()
            a = stk.pop()
            stk.append(z3.If(z3.And(a != 0, b != 0), z3.IntVal(1, ctx), z3.IntVal(0, ctx)))

    assert len(stk) == 1
    probe_bool = stk[0] == 1

    # Build source formula directly
    src_bools: list[z3.BoolRef] = []
    for atom in conjuncts:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(>=|<=|==|!=)\s*(-?\d+)$", atom)
        assert m is not None
        zv = zvars[m.group(1)]
        imm = z3.IntVal(int(m.group(3)), ctx)
        op_s = m.group(2)
        src_bools.append(zv >= imm if op_s == ">=" else zv <= imm if op_s == "<=" else zv == imm if op_s == "==" else zv != imm)

    s = z3.Solver(ctx=ctx)
    s.add(probe_bool != z3.And(*src_bools))
    exact = s.check() == z3.unsat

    lean_path = Path(__file__).resolve().parent / "lean4/KovarObsProbeBridge.lean"
    lean_res = replay_lean4_file(
        lean_path,
        [
            "KovarObsProbeBridge.probe_bounded_and_exact",
            "KovarObsProbeBridge.obs_prune_proved_sound",
        ],
    )
    accepted = bool(exact and lean_res["accepted"])
    return {
        "fn_name": fn_name,
        "accepted": accepted,
        "evidence_kind": lean_res["evidence_kind"] if accepted else "unsupported",
        "insn_count": len(insns),
        "wcet_budget_max": MAX_OBS_INSNS,
        "insns": insns,
        "lean4_kernel_replay": lean_res,
    }


def prune_runtime_obs_checks(obligations: list[dict[str, str]]) -> dict[str, Any]:
    """Prune `kernel_checked` safe-core checks while keeping `@trusted` FFI boundary probes."""
    pruned: list[str] = []
    retained_probes: list[str] = []
    for ob in obligations:
        if ob.get("evidence_kind") == "kernel_checked" and ob.get("boundary") != "trusted_ffi":
            pruned.append(ob["id"])
        else:
            retained_probes.append(ob["id"])
    return {
        "total_obligations": len(obligations),
        "pruned_kernel_checked": pruned,
        "retained_runtime_probes": retained_probes,
    }
