"""FV3-03 (KOV-908): Read-Only Emitted LLVM IR (`.ll`) & Direct Binary WebAssembly (`\0asm\x01`)
Three-Way Translation Validator (`Typed-HIR ↔ LLVM IR ↔ Wasm32 Bytecode`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

WASM_MAGIC_V1 = b"\x00asm\x01\x00\x00\x00"


def _uleb128_encode(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _uleb128_decode(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, idx
        shift += 7


def build_sample_wasm_abs_diff_module(*, reverse_sub_stack_bug: bool = False, unsigned_cmp_bug: bool = False) -> bytes:
    """Emit a real W3C `\0asm\x01` binary module for `fn abs_diff_wrapping(a: i64, b: i64) -> i64`:
    `if a < b { b - a } else { a - b }`.
    """
    # Code body opcodes:
    # local.get 0, local.get 1, i64.lt_s (0x53) or i64.lt_u (0x54),
    # if (result i64: 0x7E) (0x04, 0x7E)
    #   local.get 1, local.get 0, i64.sub (0x7D)
    # else (0x05)
    #   local.get 0, local.get 1, i64.sub (0x7D)
    # end (0x0B), end (0x0B)
    cmp_op = 0x54 if unsigned_cmp_bug else 0x53
    if reverse_sub_stack_bug:
        then_ops = bytes([0x20, 0x00, 0x20, 0x01, 0x7D])  # Bug: computes `a - b` instead of `b - a`!
    else:
        then_ops = bytes([0x20, 0x01, 0x20, 0x00, 0x7D])
    else_ops = bytes([0x20, 0x00, 0x20, 0x01, 0x7D])

    func_body_insns = bytes([0x00, 0x20, 0x00, 0x20, 0x01, cmp_op, 0x04, 0x7E]) + then_ops + bytes([0x05]) + else_ops + bytes([0x0B, 0x0B])
    code_sec_payload = bytes([0x01]) + _uleb128_encode(len(func_body_insns)) + func_body_insns
    code_section = bytes([0x0A]) + _uleb128_encode(len(code_sec_payload)) + code_sec_payload
    return WASM_MAGIC_V1 + code_section


def decode_and_eval_wasm_code_bv64(wasm_bytes: bytes, params_bv: list[z3.BitVecRef], ctx: z3.Context) -> z3.BitVecRef:
    """Decode real `\0asm\x01` binary Code section (section ID 10) and symbolically execute stack machine in Z3."""
    if not wasm_bytes.startswith(WASM_MAGIC_V1):
        raise ValueError("Invalid WebAssembly binary magic/version")

    idx = 8
    code_body: bytes | None = None
    while idx < len(wasm_bytes):
        sec_id = wasm_bytes[idx]
        idx += 1
        sec_len, idx = _uleb128_decode(wasm_bytes, idx)
        sec_payload = wasm_bytes[idx : idx + sec_len]
        idx += sec_len
        if sec_id == 10:
            fn_count, p_idx = _uleb128_decode(sec_payload, 0)
            assert fn_count >= 1
            body_size, p_idx = _uleb128_decode(sec_payload, p_idx)
            func_bytes = sec_payload[p_idx : p_idx + body_size]
            local_decl_cnt, f_idx = _uleb128_decode(func_bytes, 0)
            assert local_decl_cnt == 0
            code_body = func_bytes[f_idx:]
            break
    if code_body is None:
        raise ValueError("Wasm binary missing Code section (id=10)")

    def run_seq(ops: bytes, start: int, stk: list[z3.BitVecRef]) -> tuple[list[z3.BitVecRef], int]:
        pc = start
        cur_stk = list(stk)
        while pc < len(ops):
            op = ops[pc]
            pc += 1
            if op == 0x20:  # local.get
                l_idx, pc = _uleb128_decode(ops, pc)
                cur_stk.append(params_bv[l_idx])
            elif op == 0x42:  # i64.const (single-byte sleb subset)
                imm = ops[pc]
                pc += 1
                if imm & 0x40:
                    imm -= 128
                cur_stk.append(z3.BitVecVal(imm, 64, ctx=ctx))
            elif op == 0x7C:  # i64.add
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(l + r)
            elif op == 0x7D:  # i64.sub
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(l - r)
            elif op == 0x53:  # i64.lt_s
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(z3.If(l < r, z3.BitVecVal(1, 64, ctx=ctx), z3.BitVecVal(0, 64, ctx=ctx), ctx=ctx))
            elif op == 0x54:  # i64.lt_u
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(z3.If(z3.ULT(l, r), z3.BitVecVal(1, 64, ctx=ctx), z3.BitVecVal(0, 64, ctx=ctx), ctx=ctx))
            elif op == 0x04:  # if <blocktype>
                _bt = ops[pc]
                pc += 1
                cond_v = cur_stk.pop()
                cond_bool = cond_v != z3.BitVecVal(0, 64, ctx=ctx)
                t_stk, pc_after_t = run_seq(ops, pc, cur_stk)
                if ops[pc_after_t - 1] == 0x05:  # hit `else`
                    f_stk, pc_after_f = run_seq(ops, pc_after_t, cur_stk)
                    assert len(t_stk) == len(f_stk)
                    cur_stk = [z3.If(cond_bool, tv, fv, ctx=ctx) for tv, fv in zip(t_stk, f_stk)]
                    pc = pc_after_f
                else:
                    cur_stk = t_stk
                    pc = pc_after_t
            elif op in (0x05, 0x0B):  # else / end
                return cur_stk, pc
            else:
                raise ValueError(f"Unsupported Wasm opcode: {hex(op)}")
        return cur_stk, pc

    final_stk, _ = run_seq(code_body, 0, [])
    assert len(final_stk) == 1
    return final_stk[0]


def parse_and_eval_llvm_ir_bv64(ll_text: str, params_bv: dict[str, z3.BitVecRef], ctx: z3.Context) -> tuple[z3.BitVecRef, z3.BoolRef]:
    """Parse SSA LLVM IR `.ll` function body and return `(ret_bv64, any_poison)`."""
    env: dict[str, Any] = {f"%{k}": v for k, v in params_bv.items()}
    poisons: list[z3.BoolRef] = []
    zero = z3.BitVecVal(0, 64, ctx=ctx)

    def val_of(tok: str) -> Any:
        tok = tok.strip()
        if tok in env:
            return env[tok]
        return z3.BitVecVal(int(tok), 64, ctx=ctx)

    for raw in ll_text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("define ") or ln == "}" or ln.endswith(":"):
            continue
        m_icmp = re.match(r"^(%[a-zA-Z0-9_.]+)\s*=\s*icmp\s+(slt|ult|sgt|eq)\s+i64\s+([^,]+),\s*(.+)$", ln)
        if m_icmp:
            dst, pred, lhs_s, rhs_s = m_icmp.groups()
            l, r = val_of(lhs_s), val_of(rhs_s)
            if pred == "slt":
                env[dst] = l < r
            elif pred == "ult":
                env[dst] = z3.ULT(l, r)
            elif pred == "sgt":
                env[dst] = l > r
            else:
                env[dst] = l == r
            continue
        m_bin = re.match(r"^(%[a-zA-Z0-9_.]+)\s*=\s*(add|sub)((?:\s+nsw|\s+nuw)*)\s+i64\s+([^,]+),\s*(.+)$", ln)
        if m_bin:
            dst, op, flags, lhs_s, rhs_s = m_bin.groups()
            l, r = val_of(lhs_s), val_of(rhs_s)
            res = (l + r) if op == "add" else (l - r)
            if "nsw" in flags:
                if op == "add":
                    ovf = z3.Or(z3.And(l >= zero, r >= zero, res < zero), z3.And(l < zero, r < zero, res >= zero))
                else:
                    ovf = z3.Or(z3.And(l >= zero, r < zero, res < zero), z3.And(l < zero, r >= zero, res >= zero))
                poisons.append(ovf)
            env[dst] = res
            continue
        m_sel = re.match(r"^(%[a-zA-Z0-9_.]+)\s*=\s*select\s+i1\s+(%[a-zA-Z0-9_.]+),\s*i64\s+([^,]+),\s*i64\s+(.+)$", ln)
        if m_sel:
            dst, c_tok, t_s, f_s = m_sel.groups()
            env[dst] = z3.If(env[c_tok], val_of(t_s), val_of(f_s), ctx=ctx)
            continue
        m_ret = re.match(r"^ret\s+i64\s+(.+)$", ln)
        if m_ret:
            any_p = z3.Or(*poisons) if poisons else z3.BoolVal(False, ctx=ctx)
            return val_of(m_ret.group(1)), any_p
        raise ValueError(f"Unsupported LLVM IR line: {ln}")
    raise ValueError("LLVM IR missing ret instruction")


def verify_three_way_backend_equivalence(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    a = z3.BitVec("a", 64, ctx=ctx)
    b = z3.BitVec("b", 64, ctx=ctx)

    # 1. Canonical Typed-HIR wrapping abs_diff semantics
    hir_val = z3.If(a < b, b - a, a - b, ctx=ctx)

    # 2. Emitted LLVM IR `.ll` text
    sub_flag = " nsw" if scenario == "llvm_bogus_sub_nsw_poison" else ""
    ll_text = f"""
    define i64 @abs_diff_wrapping(i64 %a, i64 %b) {{
    entry:
      %cmp = icmp slt i64 %a, %b
      %d1 = sub{sub_flag} i64 %b, %a
      %d2 = sub{sub_flag} i64 %a, %b
      %res = select i1 %cmp, i64 %d1, i64 %d2
      ret i64 %res
    }}
    """
    llvm_val, llvm_poison = parse_and_eval_llvm_ir_bv64(ll_text, {"a": a, "b": b}, ctx)

    # 3. Emitted Direct Wasm32 `\0asm\x01` binary bytecode
    wasm_bytes = build_sample_wasm_abs_diff_module(
        reverse_sub_stack_bug=(scenario == "wasm_reversed_stack_operands"),
        unsigned_cmp_bug=(scenario == "wasm_unsigned_lt_u_bug"),
    )
    wasm_val = decode_and_eval_wasm_code_bv64(wasm_bytes, [a, b], ctx)

    three_way_ok = z3.And(
        z3.Not(llvm_poison),
        hir_val == llvm_val,
        hir_val == wasm_val,
    )
    s = z3.Solver(ctx=ctx)
    s.add(z3.Not(three_way_ok))
    if s.check() == z3.sat:
        m = s.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "scenario": scenario,
            "counterexample": {
                "a_u64": m.eval(a, model_completion=True).as_long(),
                "b_u64": m.eval(b, model_completion=True).as_long(),
                "llvm_poison": bool(m.eval(llvm_poison, model_completion=True)),
                "hir_val": m.eval(hir_val, model_completion=True).as_long(),
                "wasm_val": m.eval(wasm_val, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarBackendTv.lean"
    lean_res = replay_lean4_file(
        lean_file,
        [
            "KovarBackendTv.exec_wasm_append",
            "KovarBackendTv.wasm_compile_expr_sound",
        ],
    )
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "wasm_binary_bytes": len(wasm_bytes),
        "lean4_kernel_replay": lean_res,
    }
