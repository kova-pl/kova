"""FV2-05 (KOV-894): Pure-Kovar `rt.sync` Cancel-vs-Unlock Arbitration & Anti-ABA Prover."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import z3

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

SYNC_THEOREMS = [
    "KovarRtSync.mutex_excl_and_handover_conserved",
    "KovarRtSync.semaphore_permits_conserved",
    "KovarRtSync.wait_queue_epoch_prevents_aba",
]


def verify_rt_sync_protocol(*, scenario: str = "valid") -> dict[str, Any]:
    ctx = z3.Context()
    holders = z3.Int("holders", ctx=ctx)
    avail = z3.Int("avail", ctx=ctx)
    transit = z3.Int("transit", ctx=ctx)
    slot = z3.Int("slot", ctx=ctx)
    epoch = z3.Int("epoch", ctx=ctx)
    stale_tok_epoch = z3.Int("stale_tok_epoch", ctx=ctx)

    h_next = z3.Int("h_next", ctx=ctx)
    a_next = z3.Int("a_next", ctx=ctx)
    t_next = z3.Int("t_next", ctx=ctx)
    s_next = z3.Int("s_next", ctx=ctx)
    ep_next = z3.Int("ep_next", ctx=ctx)
    stale_accepted = z3.Bool("stale_accepted", ctx=ctx)

    pre = z3.And(
        holders >= 0,
        avail >= 0,
        transit >= 0,
        holders <= 1,
        holders + avail + transit == 1,
        slot >= 0,
        slot <= 3,
        z3.Implies(slot == 2, transit == 1),
        epoch >= 1,
        stale_tok_epoch <= epoch,
    )

    if scenario == "cancel_drops_claimed_permit":
        step = z3.And(
            slot == 2,
            transit == 1,
            h_next == holders,
            a_next == avail,
            t_next == 0,
            s_next == 0,
            ep_next == epoch + 1,
            stale_accepted == z3.BoolVal(False, ctx=ctx),
        )
    elif scenario == "dual_acquire_non_atomic":
        step = z3.And(
            holders == 1,
            transit == 0,
            h_next == holders + 1,
            a_next == 0,
            t_next == 0,
            s_next == 0,
            ep_next == epoch,
            stale_accepted == z3.BoolVal(False, ctx=ctx),
        )
    elif scenario == "missing_epoch_bump":
        step = z3.And(
            h_next == holders,
            a_next == avail,
            t_next == transit,
            s_next == 1,
            ep_next == epoch,
            stale_accepted == (stale_tok_epoch == ep_next),
            stale_tok_epoch == epoch,
        )
    else:
        t_forward = z3.And(
            slot == 2,
            transit == 1,
            h_next == holders,
            a_next == avail + 1,
            t_next == 0,
            s_next == 0,
            ep_next == epoch + 1,
            stale_accepted == (stale_tok_epoch == ep_next),
        )
        t_accept = z3.And(
            slot == 2,
            transit == 1,
            holders == 0,
            h_next == 1,
            a_next == avail,
            t_next == 0,
            s_next == 0,
            ep_next == epoch + 1,
            stale_accepted == (stale_tok_epoch == ep_next),
        )
        step = z3.Or(t_forward, t_accept)

    post = z3.And(
        h_next <= 1,
        h_next + a_next + t_next == 1,
        z3.Not(stale_accepted),
    )

    s = z3.Solver(ctx=ctx)
    s.add(pre, step, z3.Not(post))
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
                "holders_next": m.eval(h_next, model_completion=True).as_long(),
                "avail_next": m.eval(a_next, model_completion=True).as_long(),
                "transit_next": m.eval(t_next, model_completion=True).as_long(),
                "stale_accepted": bool(m.eval(stale_accepted, model_completion=True)),
            },
        }

    lean_file = Path(__file__).resolve().parent / "lean4/KovarRtSync.lean"
    lean_res = replay_lean4_file(lean_file, SYNC_THEOREMS)
    return {
        "accepted": lean_res["accepted"],
        "verdict": "proved",
        "evidence_kind": lean_res["evidence_kind"],
        "lean4_kernel_replay": lean_res,
    }
