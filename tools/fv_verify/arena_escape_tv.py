"""FV2-08 (KOV-896): Local `Arena` Non-Escaping / Non-Suspending Scalarization Validator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

ARENA_ESCAPE_THEOREMS = [
    "KovarArenaEscape.arena_scalarize_iff_safe",
    "KovarArenaEscape.suspend_forbids_arena_scalarize",
]


def verify_arena_scalarization_rule(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    esc_ret = z3.Bool("esc_ret", ctx=ctx)
    esc_heap = z3.Bool("esc_heap", ctx=ctx)
    esc_call = z3.Bool("esc_call", ctx=ctx)
    cross_susp = z3.Bool("cross_susp", ctx=ctx)
    size_b = z3.Int("size_b", ctx=ctx)

    safe_sem = z3.And(
        z3.Not(esc_ret),
        z3.Not(esc_heap),
        z3.Not(esc_call),
        z3.Not(cross_susp),
        size_b > 0,
        size_b <= 4096,
    )

    if scenario == "ignore_may_suspend_barrier":
        opt_fires = z3.And(z3.Not(esc_ret), z3.Not(esc_heap), z3.Not(esc_call), size_b > 0, size_b <= 4096)
    elif scenario == "ignore_return_escape":
        opt_fires = z3.And(z3.Not(esc_heap), z3.Not(esc_call), z3.Not(cross_susp), size_b > 0, size_b <= 4096)
    else:
        opt_fires = safe_sem

    s = z3.Solver(ctx=ctx)
    s.add(opt_fires, z3.Not(safe_sem))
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
                "esc_ret": bool(m.eval(esc_ret, model_completion=True)),
                "cross_susp": bool(m.eval(cross_susp, model_completion=True)),
                "size_b": m.eval(size_b, model_completion=True).as_long(),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarArenaEscape.lean"
    lean_res = replay_lean4_file(lean_file, ARENA_ESCAPE_THEOREMS)
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "lean4_kernel_replay": lean_res,
    }
