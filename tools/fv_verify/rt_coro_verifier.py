"""FV2-04 (KOV-893): Pure-Kovar `rt.coro` Safe Exit & O(1) Trampoline Prover."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

CORO_THEOREMS = [
    "KovarRtCoro.coro_cancel_never_uaf_frame",
    "KovarRtCoro.parent_island_write_locked_until_child_reclaimable",
    "KovarRtCoro.trampoline_bounded_host_stack",
]


def verify_rt_coro_protocol(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    phase = z3.Int("phase", ctx=ctx)
    cleanups = z3.Int("cleanups", ctx=ctx)
    children = z3.Int("children", ctx=ctx)
    frame_reclaimed = z3.Bool("frame_reclaimed", ctx=ctx)
    parent_write = z3.Bool("parent_write", ctx=ctx)
    host_stack = z3.Int("host_stack", ctx=ctx)

    phase_next = z3.Int("phase_next", ctx=ctx)
    cleanups_next = z3.Int("cleanups_next", ctx=ctx)
    children_next = z3.Int("children_next", ctx=ctx)
    fr_next = z3.Bool("fr_next", ctx=ctx)
    pw_next = z3.Bool("pw_next", ctx=ctx)
    hs_next = z3.Int("hs_next", ctx=ctx)

    def inv(ph: Any, cl: Any, ch: Any, fr: Any, pw: Any, hs: Any) -> Any:
        return z3.And(
            ph >= 0,
            ph <= 4,
            cl >= 0,
            ch >= 0,
            z3.Implies(ph == 3, cl == 0),
            z3.Implies(ph == 4, z3.And(cl == 0, ch == 0)),
            z3.Implies(fr, ph == 4),
            z3.Implies(pw, ph == 4),
            hs >= 0,
            hs <= 1,
        )

    if scenario == "early_reclaim_on_cancel":
        step = z3.And(
            phase == 0,
            cleanups >= 1,
            phase_next == 1,
            cleanups_next == cleanups,
            children_next == children,
            fr_next == z3.BoolVal(True, ctx=ctx),
            pw_next == parent_write,
            hs_next == host_stack,
        )
    elif scenario == "early_parent_write_restore":
        step = z3.And(
            phase == 1,
            children >= 1,
            phase_next == 2,
            cleanups_next == cleanups,
            children_next == children,
            fr_next == frame_reclaimed,
            pw_next == z3.BoolVal(True, ctx=ctx),
            hs_next == host_stack,
        )
    elif scenario == "nested_resume_stack_growth":
        step = z3.And(
            phase == 0,
            host_stack == 1,
            phase_next == 0,
            cleanups_next == cleanups,
            children_next == children,
            fr_next == frame_reclaimed,
            pw_next == parent_write,
            hs_next == host_stack + 1,
        )
    else:
        t_cancel = z3.And(phase == 0, phase_next == 1, cleanups_next == cleanups, children_next == children, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == host_stack)
        t_begin_unwind = z3.And(phase == 1, phase_next == 2, cleanups_next == cleanups, children_next == children, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == host_stack)
        t_step_cleanup = z3.And(phase == 2, cleanups > 0, phase_next == 2, cleanups_next == cleanups - 1, children_next == children, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == host_stack)
        t_finish_unwind = z3.And(phase == 2, cleanups == 0, phase_next == 3, cleanups_next == 0, children_next == children, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == host_stack)
        t_child_done = z3.And(children > 0, phase_next == phase, cleanups_next == cleanups, children_next == children - 1, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == host_stack)
        t_reclaimable = z3.And(phase == 3, cleanups == 0, children == 0, phase_next == 4, cleanups_next == 0, children_next == 0, fr_next == frame_reclaimed, pw_next == z3.BoolVal(True, ctx=ctx), hs_next == host_stack)
        t_reclaim = z3.And(phase == 4, phase_next == 4, cleanups_next == cleanups, children_next == children, fr_next == z3.BoolVal(True, ctx=ctx), pw_next == parent_write, hs_next == host_stack)
        t_trampoline = z3.And(host_stack == 1, phase_next == phase, cleanups_next == cleanups, children_next == children, fr_next == frame_reclaimed, pw_next == parent_write, hs_next == 1)
        step = z3.Or(t_cancel, t_begin_unwind, t_step_cleanup, t_finish_unwind, t_child_done, t_reclaimable, t_reclaim, t_trampoline)

    safety_post = z3.And(
        inv(phase_next, cleanups_next, children_next, fr_next, pw_next, hs_next),
        z3.Implies(fr_next, z3.And(phase_next == 4, cleanups_next == 0, children_next == 0)),
        z3.Implies(pw_next, z3.And(phase_next == 4, cleanups_next == 0, children_next == 0)),
        hs_next <= 1,
    )

    s = z3.Solver(ctx=ctx)
    s.add(inv(phase, cleanups, children, frame_reclaimed, parent_write, host_stack), step, z3.Not(safety_post))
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
                "phase_next": m.eval(phase_next, model_completion=True).as_long(),
                "cleanups_next": m.eval(cleanups_next, model_completion=True).as_long(),
                "children_next": m.eval(children_next, model_completion=True).as_long(),
                "frame_reclaimed_next": bool(m.eval(fr_next, model_completion=True)),
                "parent_write_next": bool(m.eval(pw_next, model_completion=True)),
                "host_stack_next": m.eval(hs_next, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarRtCoro.lean"
    lean_res = replay_lean4_file(lean_file, CORO_THEOREMS)
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "lean4_kernel_replay": lean_res,
    }
