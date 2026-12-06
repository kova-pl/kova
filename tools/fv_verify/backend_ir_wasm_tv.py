"""Compare a wrapping abs-difference model with LLVM IR and Wasm artifacts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

WASM_MAGIC_V1 = b"\x00asm\x01\x00\x00\x00"
EXPORT_NAME = "abs_diff_wrapping"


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
    while idx < len(buf) and shift < 35:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, idx
        shift += 7
    raise ValueError("Invalid or truncated Wasm integer")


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
    name = EXPORT_NAME.encode("ascii")
    exports = b"\x01" + _uleb128_encode(len(name)) + name + b"\x00\x00"
    sections = (
        (1, b"\x01\x60\x02\x7e\x7e\x01\x7e"),  # (i64, i64) -> i64
        (3, b"\x01\x00"),  # one function of type zero
        (7, exports),
        (10, code_sec_payload),
    )
    return WASM_MAGIC_V1 + b"".join(
        bytes([section]) + _uleb128_encode(len(payload)) + payload
        for section, payload in sections
    )


def decode_and_eval_wasm_code_bv64(wasm_bytes: bytes, params_bv: list[z3.BitVecRef], ctx: z3.Context) -> z3.BitVecRef:
    """Decode real `\0asm\x01` binary Code section (section ID 10) and symbolically execute stack machine in Z3."""
    if not wasm_bytes.startswith(WASM_MAGIC_V1):
        raise ValueError("Invalid WebAssembly binary magic/version")

    idx = 8
    code_body: bytes | None = None
    exported_function: int | None = None
    while idx < len(wasm_bytes):
        sec_id = wasm_bytes[idx]
        sec_len, payload_start = _uleb128_decode(wasm_bytes, idx + 1)
        idx = payload_start + sec_len
        if idx > len(wasm_bytes):
            raise ValueError("Truncated Wasm section")
        payload = wasm_bytes[payload_start:idx]
        if sec_id == 2 and _uleb128_decode(payload, 0)[0] != 0:
            raise ValueError("Imported Wasm functions are outside this validator's subset")
        if sec_id == 7:
            count, cursor = _uleb128_decode(payload, 0)
            for _ in range(count):
                name_size, cursor = _uleb128_decode(payload, cursor)
                kind_pos = cursor + name_size
                if kind_pos >= len(payload):
                    raise ValueError("Truncated Wasm export")
                name = payload[cursor:kind_pos]
                target, cursor = _uleb128_decode(payload, kind_pos + 1)
                if name == EXPORT_NAME.encode("ascii") and payload[kind_pos] == 0:
                    exported_function = target
        if sec_id == 10:
            count, cursor = _uleb128_decode(payload, 0)
            if exported_function is None or exported_function >= count:
                raise ValueError(f"No local Wasm export named {EXPORT_NAME}")
            for _ in range(exported_function + 1):
                size, cursor = _uleb128_decode(payload, cursor)
                func_bytes = payload[cursor:cursor + size]
                if len(func_bytes) != size:
                    raise ValueError("Truncated Wasm function")
                cursor += size
            local_count, start = _uleb128_decode(func_bytes, 0)
            if local_count != 0:
                raise ValueError("Additional locals are outside this validator's subset")
            code_body = func_bytes[start:]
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
                if imm & 0x80:
                    raise ValueError("Only single-byte signed constants are supported")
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
            elif op == 0x55:  # i64.gt_s
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(z3.If(l > r, z3.BitVecVal(1, 64, ctx=ctx), z3.BitVecVal(0, 64, ctx=ctx), ctx=ctx))
            elif op == 0x54:  # i64.lt_u
                r = cur_stk.pop()
                l = cur_stk.pop()
                cur_stk.append(z3.If(z3.ULT(l, r), z3.BitVecVal(1, 64, ctx=ctx), z3.BitVecVal(0, 64, ctx=ctx), ctx=ctx))
            elif op == 0x04:  # if <blocktype>
                if ops[pc] != 0x7E:
                    raise ValueError("Only i64-result Wasm if blocks are supported")
                pc += 1
                cond_v = cur_stk.pop()
                cond_bool = cond_v != z3.BitVecVal(0, 64, ctx=ctx)
                t_stk, pc_after_t = run_seq(ops, pc, cur_stk)
                if ops[pc_after_t - 1] == 0x05:  # hit `else`
                    f_stk, pc_after_f = run_seq(ops, pc_after_t, cur_stk)
                    if len(t_stk) != len(f_stk) or ops[pc_after_f - 1] != 0x0B:
                        raise ValueError("Invalid Wasm if branch stack or terminator")
                    cur_stk = [z3.If(cond_bool, tv, fv, ctx=ctx) for tv, fv in zip(t_stk, f_stk)]
                    pc = pc_after_f
                else:
                    raise ValueError("Value-producing Wasm if requires an else branch")
            elif op == 0x1B:  # select
                cond, false_value, true_value = cur_stk.pop(), cur_stk.pop(), cur_stk.pop()
                cur_stk.append(z3.If(cond != 0, true_value, false_value, ctx=ctx))
            elif op in (0x05, 0x0B):  # else / end
                return cur_stk, pc
            else:
                raise ValueError(f"Unsupported Wasm opcode: {hex(op)}")
        raise ValueError("Missing end instruction in Wasm code")

    final_stk, end = run_seq(code_body, 0, [])
    if end != len(code_body) or code_body[end - 1] != 0x0B or len(final_stk) != 1:
        raise ValueError("Invalid result stack or terminator in Wasm function")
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
            if "nuw" in flags:
                poisons.append(z3.ULT(res, l) if op == "add" else z3.ULT(l, r))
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
    """Check locally constructed examples, including mutated artifacts."""
    if scenario not in ("valid", "llvm_bogus_sub_nsw_poison", "wasm_reversed_stack_operands", "wasm_unsigned_lt_u_bug"):
        raise ValueError(f"Unknown backend model scenario: {scenario}")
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
    wasm_bytes = build_sample_wasm_abs_diff_module(
        reverse_sub_stack_bug=(scenario == "wasm_reversed_stack_operands"),
        unsigned_cmp_bug=(scenario == "wasm_unsigned_lt_u_bug"),
    )
    return {"scenario": scenario, **verify_abs_diff_artifacts(ll_text, wasm_bytes)}


def verify_abs_diff_artifacts(ll_text: str, wasm_bytes: bytes) -> dict[str, Any]:
    """Check the named exports against the same bitvector specification."""
    definition = re.search(
        rf"^\s*define i64 @{EXPORT_NAME}\(i64 %([\w.]+), i64 %([\w.]+)\)[^{{]*\{{(.*?)^\s*}}",
        ll_text, re.MULTILINE | re.DOTALL,
    )
    if definition is None:
        return {"accepted": False, "verdict": "unsupported", "reason": "missing_or_unsupported_llvm_export"}

    ctx = z3.Context()
    a = z3.BitVec("a", 64, ctx=ctx)
    b = z3.BitVec("b", 64, ctx=ctx)
    hir_val = z3.If(a < b, b - a, a - b, ctx=ctx)
    try:
        llvm_val, llvm_poison = parse_and_eval_llvm_ir_bv64(
            definition[3], {definition[1]: a, definition[2]: b}, ctx,
        )
        wasm_val = decode_and_eval_wasm_code_bv64(wasm_bytes, [a, b], ctx)
    except (ValueError, IndexError, KeyError, z3.Z3Exception) as exc:
        return {"accepted": False, "verdict": "unsupported", "reason": str(exc)}

    three_way_ok = z3.And(
        z3.Not(llvm_poison),
        hir_val == llvm_val,
        hir_val == wasm_val,
    )
    s = z3.Solver(ctx=ctx)
    s.add(z3.Not(three_way_ok))
    check = s.check()
    if check == z3.sat:
        m = s.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "counterexample": {
                "a_u64": m.eval(a, model_completion=True).as_long(),
                "b_u64": m.eval(b, model_completion=True).as_long(),
                "llvm_poison": bool(m.eval(llvm_poison, model_completion=True)),
                "hir_val": m.eval(hir_val, model_completion=True).as_long(),
                "wasm_val": m.eval(wasm_val, model_completion=True).as_long(),
            },
        }

    if check != z3.unsat:
        return {"accepted": False, "verdict": "unsupported", "reason": s.reason_unknown()}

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
        "verdict": "proved" if lean_res["accepted"] else "replay_failed",
        "evidence_kind": "smt_verdict",
        "wasm_binary_bytes": len(wasm_bytes),
        "lean4_kernel_replay": lean_res,
    }
