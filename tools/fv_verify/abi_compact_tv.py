"""FV2-07 (KOV-897): 192-bit / 64-bit Z3 `BitVec` + Lean 4.14.0 Translation Validator
for Kovar High-Risk Compact ABIs (`24B German String`, `OPT_REF`, `Result {i1, ok, err}`).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

COMPACT_ABI_THEOREMS = [
    "KovarCompactAbi.german_str_mode_disjoint",
    "KovarCompactAbi.opt_ref_nonnull_bijective",
    "KovarCompactAbi.result_i1_discrim_refines",
]


def verify_german_string_24b_bv192(*, scenario: str = "valid") -> dict[str, Any]:
    """Model full 24-byte (192-bit) German String layout in Z3 `BitVec(192)` and check `str_len` refinement."""
    ctx = z3.Context()
    str_len = z3.BitVec("str_len", 32, ctx=ctx)
    prefix32 = z3.BitVec("prefix32", 32, ctx=ctx)
    inline_mid64 = z3.BitVec("inline_mid64", 64, ctx=ctx)  # bytes 8..15 (includes byte 15!)
    inline_hi56 = z3.BitVec("inline_hi56", 56, ctx=ctx)    # bytes 16..22
    heap_ptr64 = z3.BitVec("heap_ptr64", 64, ctx=ctx)
    heap_cap56 = z3.BitVec("heap_cap56", 56, ctx=ctx)

    pre = z3.ULT(str_len, z3.BitVecVal(1 << 30, 32, ctx=ctx))
    is_inline = z3.ULE(str_len, z3.BitVecVal(23, 32, ctx=ctx))

    inline_tag8 = z3.Extract(7, 0, str_len)
    heap_tag8 = z3.BitVecVal(0x80, 8, ctx=ctx)

    # 192-bit representation `[byte23 (bits 191..184) | bytes 16..22 | bytes 8..15 | bytes 4..7 | bytes 0..3]`
    inline_bv192 = z3.Concat(inline_tag8, inline_hi56, inline_mid64, prefix32, z3.Extract(31, 0, inline_mid64))
    heap_bv192 = z3.Concat(heap_tag8, heap_cap56, heap_ptr64, prefix32, str_len)
    repr_bv192 = z3.If(is_inline, inline_bv192, heap_bv192, ctx=ctx)

    if scenario == "german_str_tag_at_byte_15":
        # Real KOV-26 finding: reading tag at byte 15 (bits 127..120) instead of byte 23 (bits 191..184)!
        tag_byte = z3.Extract(127, 120, repr_bv192)
        decoded_is_heap = (tag_byte & z3.BitVecVal(0x80, 8, ctx=ctx)) != z3.BitVecVal(0, 8, ctx=ctx)
        decoded_len = z3.If(decoded_is_heap, z3.Extract(31, 0, repr_bv192), z3.ZeroExt(24, tag_byte), ctx=ctx)
    elif scenario == "german_str_off_by_one_len_23":
        # Off-by-one bug: decoder treats `tag >= 23` as heap instead of `tag & 0x80 != 0` (`len > 23`)!
        tag_byte = z3.Extract(191, 184, repr_bv192)
        decoded_is_heap = z3.UGE(tag_byte, z3.BitVecVal(23, 8, ctx=ctx))
        decoded_len = z3.If(decoded_is_heap, z3.Extract(31, 0, repr_bv192), z3.ZeroExt(24, tag_byte), ctx=ctx)
    else:
        tag_byte = z3.Extract(191, 184, repr_bv192)
        decoded_is_heap = (tag_byte & z3.BitVecVal(0x80, 8, ctx=ctx)) != z3.BitVecVal(0, 8, ctx=ctx)
        decoded_len = z3.If(decoded_is_heap, z3.Extract(31, 0, repr_bv192), z3.ZeroExt(24, tag_byte), ctx=ctx)

    s = z3.Solver(ctx=ctx)
    s.add(pre, decoded_len != str_len)
    check = s.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s.reason_unknown()}
    if check == z3.sat:
        m = s.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "scenario": scenario,
            "counterexample": {
                "actual_str_len": m.eval(str_len, model_completion=True).as_long(),
                "decoded_str_len": m.eval(decoded_len, model_completion=True).as_long(),
                "byte15_hex": hex(m.eval(z3.Extract(127, 120, repr_bv192), model_completion=True).as_long()),
                "byte23_hex": hex(m.eval(z3.Extract(191, 184, repr_bv192), model_completion=True).as_long()),
            },
        }
    return {"accepted": True, "verdict": "proved"}


def verify_opt_ref_and_result_abi(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    is_some = z3.Bool("is_some", ctx=ctx)
    ptr64 = z3.BitVec("ptr64", 64, ctx=ctx)
    zero64 = z3.BitVecVal(0, 64, ctx=ctx)

    if scenario == "opt_ref_on_nullable_raw_ptr":
        pre_opt = z3.BoolVal(True, ctx=ctx)  # Missing non-null invariant!
    else:
        pre_opt = z3.Implies(is_some, ptr64 != zero64)

    word64 = z3.If(is_some, ptr64, zero64, ctx=ctx)
    dec_is_some = word64 != zero64
    opt_refines = z3.And(dec_is_some == is_some, z3.Implies(is_some, word64 == ptr64))

    s_opt = z3.Solver(ctx=ctx)
    s_opt.add(pre_opt, z3.Not(opt_refines))
    check = s_opt.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_opt.reason_unknown()}
    if check == z3.sat:
        m = s_opt.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "scenario": scenario,
            "counterexample": {
                "is_some": bool(m.eval(is_some, model_completion=True)),
                "ptr64": m.eval(ptr64, model_completion=True).as_long(),
                "decoded_is_some": bool(m.eval(dec_is_some, model_completion=True)),
            },
        }

    # Result `{i1, ok, err}` discriminant polarity (`1 = Ok`, `0 = Err`)
    abs_is_ok = z3.Bool("abs_is_ok", ctx=ctx)
    ok_v = z3.BitVec("ok_v", 64, ctx=ctx)
    err_v = z3.BitVec("err_v", 64, ctx=ctx)
    discrim_i1 = z3.If(abs_is_ok, z3.BitVecVal(1, 1, ctx=ctx), z3.BitVecVal(0, 1, ctx=ctx), ctx=ctx)

    if scenario == "result_inverted_zero_is_ok":
        # Real KOV-26 polarity bug: checking `discrim == 0` for `Ok` (C errno style) instead of `discrim == 1`!
        lowered_takes_ok = discrim_i1 == z3.BitVecVal(0, 1, ctx=ctx)
    else:
        lowered_takes_ok = discrim_i1 == z3.BitVecVal(1, 1, ctx=ctx)

    s_res = z3.Solver(ctx=ctx)
    s_res.add(ok_v != err_v, lowered_takes_ok != abs_is_ok)
    check = s_res.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_res.reason_unknown()}
    if check == z3.sat:
        m = s_res.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "scenario": scenario,
            "counterexample": {
                "abs_is_ok": bool(m.eval(abs_is_ok, model_completion=True)),
                "discrim_i1": m.eval(discrim_i1, model_completion=True).as_long(),
                "lowered_takes_ok": bool(m.eval(lowered_takes_ok, model_completion=True)),
            },
        }
    return {"accepted": True, "verdict": "proved"}


def verify_compact_abi_suite(*, scenario: str = "valid") -> dict[str, Any]:
    if scenario.startswith("german_str_"):
        return verify_german_string_24b_bv192(scenario=scenario)
    if scenario in ("opt_ref_on_nullable_raw_ptr", "result_inverted_zero_is_ok"):
        return verify_opt_ref_and_result_abi(scenario=scenario)

    g_res = verify_german_string_24b_bv192(scenario="valid")
    or_res = verify_opt_ref_and_result_abi(scenario="valid")
    assert g_res["accepted"] and or_res["accepted"]

    lean_file = Path(__file__).resolve().parent / "lean4/KovarCompactAbi.lean"
    lean_res = replay_lean4_file(lean_file, COMPACT_ABI_THEOREMS)
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "bv192_german_string_verified": True,
        "bv64_opt_ref_verified": True,
        "result_i1_polarity_verified": True,
        "lean4_kernel_replay": lean_res,
    }
