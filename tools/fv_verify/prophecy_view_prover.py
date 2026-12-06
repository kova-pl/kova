"""FV3-02 (KOV-907): Zero-Syntax-Intrusion Mutable Borrow Prophecy (`final(x)`) & `@view` Container Prover."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

PROPHECY_VIEW_THEOREMS = [
    "KovarProphecyView.prophecy_choose_mut_sound",
    "KovarProphecyView.vec_push_pop_view_exact",
    "KovarProphecyView.frozen_island_frame_preserved",
]


def verify_prophecy_reborrow_and_view(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    pick_a = z3.Bool("pick_a", ctx=ctx)
    a_old = z3.Int("a_old", ctx=ctx)
    a_final = z3.Int("a_final", ctx=ctx)
    b_old = z3.Int("b_old", ctx=ctx)
    b_final = z3.Int("b_final", ctx=ctx)
    r_cur = z3.Int("r_cur", ctx=ctx)
    r_final = z3.Int("r_final", ctx=ctx)
    delta = z3.Int("delta", ctx=ctx)

    if scenario == "wrong_branch_reborrow_alias":
        # Bug: `choose_mut` returns `a` on BOTH branches, violating `final(a) == old(a)` when `pick_a == false`!
        choose_contract = z3.And(r_cur == a_old, a_final == r_final, b_final == b_old)
    elif scenario == "forgot_unselected_prophecy_frame":
        # Bug: unselected borrow `b_final` left unconstrained (clobbered)!
        choose_contract = z3.If(
            pick_a,
            z3.And(r_cur == a_old, a_final == r_final),
            z3.And(r_cur == b_old, b_final == r_final),
            ctx=ctx,
        )
    else:
        choose_contract = z3.If(
            pick_a,
            z3.And(r_cur == a_old, a_final == r_final, b_final == b_old),
            z3.And(r_cur == b_old, b_final == r_final, a_final == a_old),
            ctx=ctx,
        )

    caller_mutation = (r_final == r_cur + delta)
    caller_ensures = z3.If(
        pick_a,
        z3.And(a_final == a_old + delta, b_final == b_old),
        z3.And(b_final == b_old + delta, a_final == a_old),
        ctx=ctx,
    )

    s = z3.Solver(ctx=ctx)
    s.add(delta != 0, choose_contract, caller_mutation, z3.Not(caller_ensures))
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
                "pick_a": bool(m.eval(pick_a, model_completion=True)),
                "a_old": m.eval(a_old, model_completion=True).as_long(),
                "a_final": m.eval(a_final, model_completion=True).as_long(),
                "b_old": m.eval(b_old, model_completion=True).as_long(),
                "b_final": m.eval(b_final, model_completion=True).as_long(),
            },
        }

    # Check container `@view` sequence theory (Z3 Array + length projection)
    arr = z3.Array("vec_arr", z3.IntSort(ctx), z3.IntSort(ctx))
    v_len = z3.Int("v_len", ctx=ctx)
    v_cap = z3.Int("v_cap", ctx=ctx)
    elem = z3.Int("elem", ctx=ctx)

    if scenario == "unchecked_push_past_capacity":
        push_guard = (v_len >= 0)
    else:
        push_guard = z3.And(v_len >= 0, v_len < v_cap)

    arr_pushed = z3.Store(arr, v_len, elem)
    len_pushed = v_len + 1
    popped_elem = z3.Select(arr_pushed, len_pushed - 1)
    view_post = z3.And(len_pushed <= v_cap, popped_elem == elem)

    s_vec = z3.Solver(ctx=ctx)
    s_vec.add(v_cap >= 0, push_guard, z3.Not(view_post))
    check = s_vec.check()
    if check == z3.unknown:
        return {"accepted": False, "verdict": "unsupported", "evidence_kind": "unsupported", "reason": s_vec.reason_unknown()}
    if check == z3.sat:
        m = s_vec.model()
        return {
            "accepted": False,
            "verdict": "refuted",
            "scenario": scenario,
            "counterexample": {
                "v_len": m.eval(v_len, model_completion=True).as_long(),
                "v_cap": m.eval(v_cap, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarProphecyView.lean"
    lean_res = replay_lean4_file(lean_file, PROPHECY_VIEW_THEOREMS)
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "lean4_kernel_replay": lean_res,
    }
