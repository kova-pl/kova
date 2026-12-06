#!/usr/bin/env python3
"""FV2-02 (KOV-891): `struct` Fields, `Option`/`Result` (`?` Early-Return),
Modular Interprocedural Contract Calls (`@requires`/`@ensures`/`@modifies`), and 64-bit Bitwise Prover.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

U64_MASK = (1 << 64) - 1


@dataclass(frozen=True)
class CalleeSummary:
    name: str
    modifies: tuple[str, ...]
    callee_proved: bool


def verify_struct_span_advance_unit(*, allow_negative_delta_bug: bool = False) -> dict[str, Any]:
    """Verify `SpanSlice.advance(mut s, delta) -> Result[i64, i64]` with `?` check and struct invariant."""
    z3.set_param(proof=True)
    ctx = z3.Context()

    s_start = z3.Int("s_start", ctx=ctx)
    s_len = z3.Int("s_len", ctx=ctx)
    s_cap = z3.Int("s_cap", ctx=ctx)
    delta = z3.Int("delta", ctx=ctx)

    old_start, old_len, old_cap = s_start, s_len, s_cap
    struct_inv_pre = z3.And(s_start >= 0, s_len >= 0, s_start + s_len <= s_cap)

    # `check_delta(delta, s.len)?` early-returns Err(-1) when invalid
    if allow_negative_delta_bug:
        # Buggy guard forgets `delta < 0`!
        is_err = delta > s_len
    else:
        is_err = z3.Or(delta < 0, delta > s_len)

    err_val = z3.IntVal(-1, ctx=ctx)
    next_start = z3.If(is_err, s_start, s_start + delta, ctx=ctx)
    next_len = z3.If(is_err, s_len, s_len - delta, ctx=ctx)
    next_cap = s_cap
    ok_val = next_start

    struct_inv_post = z3.And(next_start >= 0, next_len >= 0, next_start + next_len <= next_cap)
    ok_post = z3.And(
        struct_inv_post,
        ok_val == old_start + delta,
        next_start + next_len == old_start + old_len,
    )
    # On `?` error early-return, struct fields must remain unchanged (`next == old`) and `err_val < 0`!
    err_post = z3.And(
        err_val < 0,
        next_start == old_start,
        next_len == old_len,
        next_cap == old_cap,
    )

    dual_track_goal = z3.And(
        z3.Implies(z3.Not(is_err), ok_post),
        z3.Implies(is_err, err_post),
    )

    s = z3.Solver(ctx=ctx)
    s.add(struct_inv_pre, z3.Not(dual_track_goal))
    chk = s.check()
    if chk == z3.sat:
        m = s.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "evidence_kind": "smt_verdict",
            "counterexample": {
                "s.start": m.eval(s_start, model_completion=True).as_long(),
                "s.len": m.eval(s_len, model_completion=True).as_long(),
                "s.cap": m.eval(s_cap, model_completion=True).as_long(),
                "delta": m.eval(delta, model_completion=True).as_long(),
            },
        }

    prf = s.proof().sexpr()
    lean_file = Path(__file__).resolve().parent / "lean4/KovarAdtBitwise.lean"
    lean_res = replay_lean4_file(
        lean_file,
        [
            "KovarAdtBitwise.try_result_bind_wp_exact",
            "KovarAdtBitwise.struct_span_advance_preserves_valid",
        ],
    )
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "z3_proof_sha256": hashlib.sha256(prf.encode("utf-8")).hexdigest(),
        "lean4_kernel_replay": lean_res,
    }


def verify_modular_interproc_call(
    *,
    caller_Satisfies_callee_req: bool = True,
    callee_clobbers_unlisted_var: bool = False,
    callee_has_closed_proof: bool = True,
) -> dict[str, Any]:
    """Verify modular call substitution with `@requires` check, `@modifies` havoc, and `@ensures` assumption."""
    z3.set_param(proof=True)
    ctx = z3.Context()

    # Caller state: `quota` (untouched frame) and `used` (in `@modifies(used)`)
    quota = z3.Int("quota", ctx=ctx)
    used0 = z3.Int("used0", ctx=ctx)
    req_amt = z3.Int("req_amt", ctx=ctx)

    caller_pre = z3.And(quota >= 100, used0 >= 0, used0 + req_amt <= quota)
    if caller_Satisfies_callee_req:
        guard = req_amt >= 0
    else:
        guard = z3.BoolVal(True, ctx=ctx)  # Bug: forgets `req_amt >= 0` required by `reserve_budget`!

    # Obligation 1: Caller context implies callee `@requires(req_amt >= 0 && used + req_amt <= quota)`
    callee_req = z3.And(req_amt >= 0, used0 + req_amt <= quota)
    s_req = z3.Solver(ctx=ctx)
    s_req.add(caller_pre, guard, z3.Not(callee_req))
    check = s_req.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_req.reason_unknown()}
    if check == z3.sat:
        m = s_req.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "failed_obligation": "vc_callsite_requires",
            "counterexample": {
                "quota": m.eval(quota, model_completion=True).as_long(),
                "used0": m.eval(used0, model_completion=True).as_long(),
                "req_amt": m.eval(req_amt, model_completion=True).as_long(),
            },
        }

    # Havoc variables in `@modifies`: `used1` is fresh Skolem; if buggy clobber, `quota` is also havoc'd!
    used1 = z3.Int("used1_skolem", ctx=ctx)
    quota_after = z3.Int("quota_clobbered", ctx=ctx) if callee_clobbers_unlisted_var else quota
    ret_skolem = z3.Int("ret_skolem", ctx=ctx)
    callee_ens = z3.And(used1 == used0 + req_amt, ret_skolem == quota - used1)

    caller_post = z3.And(quota_after >= 100, ret_skolem >= 0, used1 + ret_skolem == quota_after)
    s_post = z3.Solver(ctx=ctx)
    s_post.add(caller_pre, guard, callee_req, callee_ens, z3.Not(caller_post))
    check = s_post.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_post.reason_unknown()}
    if check == z3.sat:
        m = s_post.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "failed_obligation": "vc_caller_frame_or_ensures",
            "counterexample": {
                "quota_before": m.eval(quota, model_completion=True).as_long(),
                "quota_after": m.eval(quota_after, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarAdtBitwise.lean"
    lean_res = replay_lean4_file(lean_file, ["KovarAdtBitwise.modular_call_frame_separation"])
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "closure_status": "closed" if callee_has_closed_proof else "conditional_on_callee",
        "evidence_kind": lean_res["evidence_kind"],
        "z3_req_proof_sha256": hashlib.sha256(s_req.proof().sexpr().encode("utf-8")).hexdigest(),
        "z3_post_proof_sha256": hashlib.sha256(s_post.proof().sexpr().encode("utf-8")).hexdigest(),
    }


def verify_bv64_bitwise_fn(*, shift_amount_expr: str = "32") -> dict[str, Any]:
    """Verify 64-bit `(gen << sh) | (slot & 0xFFFFFFFF)` bit-packing & shift-bounds safety."""
    z3.set_param(proof=True)
    ctx = z3.Context()
    gen_bv = z3.BitVec("gen_bv", 64, ctx=ctx)
    slot_bv = z3.BitVec("slot_bv", 64, ctx=ctx)
    sh_bv = z3.BitVec("sh_bv", 64, ctx=ctx) if shift_amount_expr == "dynamic_unchecked" else z3.BitVecVal(int(shift_amount_expr), 64, ctx=ctx)

    pre = z3.And(
        z3.ULT(gen_bv, z3.BitVecVal(1 << 32, 64, ctx=ctx)),
        z3.ULT(slot_bv, z3.BitVecVal(1 << 32, 64, ctx=ctx)),
    )
    shift_safe = z3.ULT(sh_bv, z3.BitVecVal(64, 64, ctx=ctx))

    s_sh = z3.Solver(ctx=ctx)
    s_sh.add(pre, z3.Not(shift_safe))
    check = s_sh.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_sh.reason_unknown()}
    if check == z3.sat:
        m = s_sh.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "failed_obligation": "vc_bitwise_shift_in_range",
            "counterexample": {"shift": m.eval(sh_bv, model_completion=True).as_long()},
        }

    packed = (gen_bv << sh_bv) | (slot_bv & z3.BitVecVal(0xFFFFFFFF, 64, ctx=ctx))
    unpacked_gen = z3.LShR(packed, sh_bv)
    unpacked_slot = packed & z3.BitVecVal(0xFFFFFFFF, 64, ctx=ctx)
    goal = z3.And(unpacked_gen == gen_bv, unpacked_slot == slot_bv)

    s_eq = z3.Solver(ctx=ctx)
    s_eq.add(pre, z3.Not(goal))
    check = s_eq.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_eq.reason_unknown()}
    if check == z3.sat:
        m = s_eq.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "failed_obligation": "vc_bitwise_roundtrip",
            "counterexample": {
                "gen": m.eval(gen_bv, model_completion=True).as_long(),
                "slot": m.eval(slot_bv, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarAdtBitwise.lean"
    lean_res = replay_lean4_file(lean_file, ["KovarAdtBitwise.packed_u64_handle_roundtrip"])
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "z3_proof_sha256": hashlib.sha256(s_eq.proof().sexpr().encode("utf-8")).hexdigest(),
    }
