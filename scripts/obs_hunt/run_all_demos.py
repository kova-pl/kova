#!/usr/bin/env python3
"""
End-to-End Verification Runner for Keel RFC-0012 (`scripts/obs_hunt/`).

Runs and asserts all four closed-loop capabilities live:
  1. Dynamic Invariant Template Miner + 4-Gate Anti-Noise Filter + Why3/Z3
     Apportionment Bug Hunting + Concrete Replay Oracle + Keel Regression Synthesis
  2. Z3 Predictive Lock-Order Deadlock Detection from 1 Normal Contention-Free Trace
  3. Z3 Predictive Async Fiber Suspension TOCTOU Detection from 1 Normal Sequential Trace
     (plus negative soundness test: holding a per-key lock across critical section is UNSAT)
  4. Multi-Domain Template Coverage (State DAG T5, Err Rollback T6, Collection Bounds T8/T9,
     Quota Ceiling T11, Monotonic Version T12)
"""

from __future__ import annotations
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

from invariant_templates import (
    DynamicInvariantMiner,
    FieldSpec,
    SemanticDim,
    synthesize_keel_regression_test,
)
from predictive_concurrency_hunter import (
    KeelObsEventKind,
    KeelObsEventRec,
    predict_async_toctou_z3,
    predict_lock_deadlocks_z3,
)


def settle_apportion_v1(a_price: int, b_price: int, a_voucher: int, store_coupon: int) -> dict[str, int]:
    total_gross = a_price + b_price
    actual_sc = 0 if total_gross < 10000 else store_coupon
    net_total = total_gross - a_voucher - actual_sc
    share_a = (actual_sc * a_price) // total_gross
    a_paid = a_price - a_voucher - share_a
    b_paid = net_total - a_paid
    return {"net_total": net_total, "a_paid": a_paid, "b_paid": b_paid}


def run_suite_1_why3_closed_loop() -> None:
    print("=" * 74)
    print("[Suite 1] Dynamic Invariant Template Miner + Why3/Z3 + Concrete Replay")
    print("=" * 74)

    rng = random.Random(20261128)
    samples = []
    for idx in range(200):
        ap = rng.randint(1000, 20000)
        bp = rng.randint(1000, 20000)
        av = rng.randint(0, int(ap * 0.3))
        sc = rng.choice([0, 1000, 1500, 2000, 3000])
        out = settle_apportion_v1(ap, bp, av, sc)
        samples.append({
            "in": {
                "user_id": 10000 + idx,
                "order_id": 900000 + idx,
                "a_price": ap,
                "b_price": bp,
                "a_voucher": av,
                "store_coupon": sc,
            },
            "out": {
                "order_id": 900000 + idx,
                **out,
            },
            "status": "Ok",
        })

    fields = [
        FieldSpec("user_id", SemanticDim.OPAQUE_ID, "in"),
        FieldSpec("order_id", SemanticDim.OPAQUE_ID, "in"),
        FieldSpec("order_id", SemanticDim.OPAQUE_ID, "out"),
        FieldSpec("a_price", SemanticDim.MONEY_AMOUNT, "in"),
        FieldSpec("b_price", SemanticDim.MONEY_AMOUNT, "in"),
        FieldSpec("a_voucher", SemanticDim.MONEY_AMOUNT, "in"),
        FieldSpec("store_coupon", SemanticDim.MONEY_AMOUNT, "in"),
        FieldSpec("net_total", SemanticDim.MONEY_AMOUNT, "out"),
        FieldSpec("a_paid", SemanticDim.MONEY_AMOUNT, "out"),
        FieldSpec("b_paid", SemanticDim.MONEY_AMOUNT, "out"),
    ]

    miner = DynamicInvariantMiner(min_support=32, min_distinct=3)
    invariants = miner.mine_postconditions(fields, samples)
    assert invariants, "Expected non-empty mined invariants"
    assert all("user_id" not in inv.keel_expr and "order_id" not in inv.keel_expr for inv in invariants), (
        "Gate 1 failed: OPAQUE_ID leaked into mined invariants!"
    )

    print(f"Mined {len(invariants)} noise-free postconditions from 200 online samples:")
    for inv in invariants:
        print(f"  - [{inv.template_id}] @ensures(|res| {inv.keel_expr})")

    ensures_lines = "\n".join(
        f"    ensures  {{ [@expl:{inv.expl_tag}] {inv.whyml_expr} }}" for inv in invariants
    )
    mlcfg_src = f"""module Order_Apportion_AutoHunt
  use int.Int
  use int.ComputerDivision
  use mach.int.Int64

  type split_res = {{
    net_total : int64;
    a_paid    : int64;
    b_paid    : int64;
  }}

  let cfg settle_apportion
    (a_price      [@model_trace:a_price]      : int64)
    (b_price      [@model_trace:b_price]      : int64)
    (a_voucher    [@model_trace:a_voucher]    : int64)
    (store_coupon [@model_trace:store_coupon] : int64) : split_res
    requires {{ 100 <= Int64.to_int a_price <= 100000 }}
    requires {{ 100 <= Int64.to_int b_price <= 100000 }}
    requires {{ 0 <= Int64.to_int a_voucher <= Int64.to_int a_price }}
    requires {{ 0 <= Int64.to_int store_coupon <= 3000 }}
{ensures_lines}
  =
  var total_gross : int64;
  var actual_sc   : int64;
  var net_total   : int64;
  var share_a     : int64;
  var a_paid      : int64;
  var b_paid      : int64;
  {{
    total_gross <- a_price + b_price;
    switch (total_gross < (10000 : int64))
    | True  -> goto BB_no_sc
    | False -> goto BB_with_sc
    end
  }}
  BB_no_sc {{
    actual_sc <- (0 : int64);
    goto BB_join
  }}
  BB_with_sc {{
    actual_sc <- store_coupon;
    goto BB_join
  }}
  BB_join {{
    net_total <- total_gross - a_voucher - actual_sc;
    share_a   <- (actual_sc * a_price) / total_gross;
    a_paid    <- a_price - a_voucher - share_a;
    b_paid    <- net_total - a_paid;
    return {{ net_total = net_total; a_paid = a_paid; b_paid = b_paid }}
  }}
end
"""

    with tempfile.TemporaryDirectory() as tmpdir:
        mlcfg_path = Path(tmpdir) / "auto_hunt.mlcfg"
        mlcfg_path.write_text(mlcfg_src, encoding="utf-8")
        t0 = time.perf_counter()
        proc = subprocess.run(
            ["why3", "prove", "-P", "Z3,4.8.12,counterexamples", "-a", "split_vc", "-t", "1", "--check-ce", str(mlcfg_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    blocks = proc.stdout.split("File auto_hunt.mlcfg:")
    confirmed = []
    rejected_spurious = 0
    for blk in blocks[1:]:
        vals = {}
        for var in ("a_price", "b_price", "a_voucher", "store_coupon"):
            m = re.search(rf"\b{var}\s*=\s*\{{int64'int\s*=>\s*(-?\d+)", blk)
            if m:
                vals[var] = int(m.group(1))
        if len(vals) == 4:
            if (
                100 <= vals["a_price"] <= 100000
                and 100 <= vals["b_price"] <= 100000
                and 0 <= vals["a_voucher"] <= vals["a_price"]
                and 0 <= vals["store_coupon"] <= 3000
            ):
                actual_out = settle_apportion_v1(**vals)
                broken = [inv.keel_expr for inv in invariants if not inv.check_fn(vals, actual_out)]
                if broken:
                    confirmed.append((vals, actual_out, broken))
                else:
                    rejected_spurious += 1

    assert confirmed, "Expected Why3+Z3 to uncover at least 1 confirmed apportionment bug!"
    vals, actual_out, broken = confirmed[0]
    reg_test = synthesize_keel_regression_test("settle_apportion", vals, broken)
    print(f"\nWhy3 + Concrete Replay Oracle completed in {elapsed_ms:.0f} ms:")
    print(f"  - Spurious nonlinear timeout candidates filtered out : {rejected_spurious}")
    print(f"  - Confirmed zero-false-positive counterexamples      : {len(confirmed)}")
    print(f"  - Witness input  : {vals}")
    print(f"  - Actual output  : {actual_out}")
    print(f"  - Broken rules   : {broken}")
    print("  - Synthesized Keel regression test:\n" + "\n".join("      " + ln for ln in reg_test.splitlines()))


def run_suite_2_predictive_deadlock() -> None:
    print("\n" + "=" * 74)
    print("[Suite 2] Normal Contention-Free Trace -> Z3 Lock-Order Deadlock Prediction")
    print("=" * 74)

    normal_trace = [
        KeelObsEventRec(0, 1_000_000, 100, 1, 900, 0, KeelObsEventKind.TASK_SPAWN, target_id=101),
        KeelObsEventRec(1, 1_010_000, 100, 1, 901, 0, KeelObsEventKind.TASK_SPAWN, target_id=102),
        KeelObsEventRec(2, 1_100_000, 101, 1, 1001, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(3, 1_200_000, 101, 1, 1002, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(4, 1_300_000, 101, 1, 1003, 1, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(5, 1_400_000, 101, 1, 1004, 1, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(6, 11_100_000, 102, 1, 2001, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(7, 11_200_000, 102, 1, 2002, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(8, 11_300_000, 102, 1, 2003, 2, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(9, 11_400_000, 102, 1, 2004, 2, KeelObsEventKind.LOCK_RELEASE, target_id=2),
    ]

    t0 = time.perf_counter()
    deadlocks = predict_lock_deadlocks_z3(normal_trace)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert len(deadlocks) == 1, f"Expected 1 predicted deadlock, got {len(deadlocks)}"
    dl = deadlocks[0]
    print(f"Z3 solved causal reordering in {dt_ms:.2f} ms -> PREDICTED DEADLOCK FOUND!")
    print(
        f"  - Cycle: Fiber {dl.fiber_a} holds Lock({dl.lock_held_by_a}) waiting for Lock({dl.lock_wanted_by_a}) @site={dl.site_a_wait}\n"
        f"           Fiber {dl.fiber_b} holds Lock({dl.lock_held_by_b}) waiting for Lock({dl.lock_wanted_by_b}) @site={dl.site_b_wait}"
    )
    for step, fid, kind, target, site in dl.witness_schedule:
        print(f"      step {step}: Fiber {fid} -> {kind:<22} target={target} (site_id={site})")

    gated_trace = [
        KeelObsEventRec(0, 1_000_000, 101, 1, 1000, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=99),
        KeelObsEventRec(1, 1_100_000, 101, 1, 1001, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(2, 1_200_000, 101, 1, 1002, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(3, 1_300_000, 101, 1, 1003, 1, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(4, 1_400_000, 101, 1, 1004, 1, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(5, 1_500_000, 101, 1, 1005, 1, KeelObsEventKind.LOCK_RELEASE, target_id=99),
        KeelObsEventRec(6, 9_000_000, 102, 1, 2000, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=99),
        KeelObsEventRec(7, 9_100_000, 102, 1, 2001, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=2),
        KeelObsEventRec(8, 9_200_000, 102, 1, 2002, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=1),
        KeelObsEventRec(9, 9_300_000, 102, 1, 2003, 2, KeelObsEventKind.LOCK_RELEASE, target_id=1),
        KeelObsEventRec(10, 9_400_000, 102, 1, 2004, 2, KeelObsEventKind.LOCK_RELEASE, target_id=2),
        KeelObsEventRec(11, 9_500_000, 102, 1, 2005, 2, KeelObsEventKind.LOCK_RELEASE, target_id=99),
    ]
    assert predict_lock_deadlocks_z3(gated_trace) == [], "Gatelock soundness check failed: expected UNSAT!"
    print("  - Soundness check (common gate lock 99): UNSAT (0 false positives)")


def run_suite_3_predictive_async_toctou() -> None:
    print("\n" + "=" * 74)
    print("[Suite 3] Normal Sequential Fiber Trace -> Z3 Async Suspension TOCTOU")
    print("=" * 74)

    normal_async_trace = [
        KeelObsEventRec(0, 1_000_000, 201, 1, 3010, 1, KeelObsEventKind.PROBE_STATE_READ, target_id=42, target_gen=7, scalar_val=10000),
        KeelObsEventRec(1, 1_100_000, 201, 1, 3015, 1, KeelObsEventKind.TASK_SUSPEND, target_id=5001),
        KeelObsEventRec(2, 5_000_000, 201, 1, 3016, 1, KeelObsEventKind.TASK_RESUME, target_id=5001),
        KeelObsEventRec(3, 5_100_000, 201, 1, 3020, 1, KeelObsEventKind.PROBE_STATE_WRITE, target_id=42, target_gen=7, scalar_val=2000),
        KeelObsEventRec(4, 55_000_000, 202, 1, 3010, 2, KeelObsEventKind.PROBE_STATE_READ, target_id=42, target_gen=7, scalar_val=2000),
        KeelObsEventRec(5, 55_100_000, 202, 1, 3015, 2, KeelObsEventKind.TASK_SUSPEND, target_id=5002),
        KeelObsEventRec(6, 59_000_000, 202, 1, 3016, 2, KeelObsEventKind.TASK_RESUME, target_id=5002),
        KeelObsEventRec(7, 59_100_000, 202, 1, 3020, 2, KeelObsEventKind.PROBE_STATE_WRITE, target_id=42, target_gen=7, scalar_val=500),
    ]

    t0 = time.perf_counter()
    toctous = predict_async_toctou_z3(normal_async_trace)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert len(toctous) >= 1, "Expected Z3 to detect unguarded async suspension TOCTOU!"
    bug = toctous[0]
    print(f"Z3 solved async causal reordering in {dt_ms:.2f} ms -> ASYNC TOCTOU CONFIRMED!")
    print(
        f"  - Resource SlotMap Handle(idx={bug.resource_key[0]}, gen={bug.resource_key[1]}):\n"
        f"    Fiber {bug.victim_fiber} reads @site={bug.read_site_id}, suspends @site={bug.suspend_site_id}, "
        f"and before it writes @site={bug.write_site_id},\n"
        f"    Fiber {bug.interfering_fiber} can interleave a conflicting write @site={bug.interfering_write_site_id}!"
    )
    for step, fid, kind, target, site in bug.witness_schedule:
        print(f"      step {step}: Fiber {fid} -> {kind:<18} target={target} (site_id={site})")

    locked_async_trace = [
        KeelObsEventRec(0, 1_000_000, 201, 1, 3005, 1, KeelObsEventKind.LOCK_ACQUIRE, target_id=42),
        KeelObsEventRec(1, 1_050_000, 201, 1, 3010, 1, KeelObsEventKind.PROBE_STATE_READ, target_id=42, target_gen=7, scalar_val=10000),
        KeelObsEventRec(2, 1_100_000, 201, 1, 3015, 1, KeelObsEventKind.TASK_SUSPEND, target_id=5001),
        KeelObsEventRec(3, 5_000_000, 201, 1, 3016, 1, KeelObsEventKind.TASK_RESUME, target_id=5001),
        KeelObsEventRec(4, 5_100_000, 201, 1, 3020, 1, KeelObsEventKind.PROBE_STATE_WRITE, target_id=42, target_gen=7, scalar_val=2000),
        KeelObsEventRec(5, 5_200_000, 201, 1, 3025, 1, KeelObsEventKind.LOCK_RELEASE, target_id=42),
        KeelObsEventRec(6, 55_000_000, 202, 1, 3005, 2, KeelObsEventKind.LOCK_ACQUIRE, target_id=42),
        KeelObsEventRec(7, 55_050_000, 202, 1, 3010, 2, KeelObsEventKind.PROBE_STATE_READ, target_id=42, target_gen=7, scalar_val=2000),
        KeelObsEventRec(8, 55_100_000, 202, 1, 3015, 2, KeelObsEventKind.TASK_SUSPEND, target_id=5002),
        KeelObsEventRec(9, 59_000_000, 202, 1, 3016, 2, KeelObsEventKind.TASK_RESUME, target_id=5002),
        KeelObsEventRec(10, 59_100_000, 202, 1, 3020, 2, KeelObsEventKind.PROBE_STATE_WRITE, target_id=42, target_gen=7, scalar_val=500),
        KeelObsEventRec(11, 59_200_000, 202, 1, 3025, 2, KeelObsEventKind.LOCK_RELEASE, target_id=42),
    ]
    assert predict_async_toctou_z3(locked_async_trace) == [], "Per-wallet lock soundness check failed!"
    print("  - Soundness check (per-wallet lock held across suspension): UNSAT (0 false positives)")


def run_suite_4_multi_domain_templates() -> None:
    print("\n" + "=" * 74)
    print("[Suite 4] Multi-Domain Template Library (State / Rollback / Slice / Quota)")
    print("=" * 74)

    rng = random.Random(42)
    samples = []
    for i in range(60):
        limit = 1000
        res_prev = rng.randint(50, 400)
        com_prev = rng.randint(50, 400)
        amt = res_prev if i % 5 == 0 else rng.randint(10, 200)
        in_state = 0 if i % 7 == 0 else 1
        in_len = rng.randint(5, 50)
        ver = 10 + i
        if amt <= res_prev:
            samples.append({
                "in": {
                    "req_id": 88000 + i,
                    "limit": limit,
                    "reserved": res_prev,
                    "committed": com_prev,
                    "state": in_state,
                    "buf_len": in_len,
                    "handle_gen": 3,
                    "slot_gen": 3,
                    "version": ver,
                },
                "out": {
                    "reserved": res_prev - amt,
                    "committed": com_prev + amt,
                    "state": 2 if res_prev == amt else 1,
                    "buf_len": in_len + 1,
                    "cursor_idx": rng.randint(0, in_len - 1),
                    "version": ver + 1,
                },
                "status": "Ok",
            })
        else:
            samples.append({
                "in": {
                    "req_id": 88000 + i,
                    "limit": limit,
                    "reserved": res_prev,
                    "committed": com_prev,
                    "state": 1,
                    "buf_len": in_len,
                    "handle_gen": 3,
                    "slot_gen": 3,
                    "version": ver,
                },
                "out": {
                    "reserved": res_prev,
                    "committed": com_prev,
                    "state": 1,
                    "buf_len": in_len,
                    "cursor_idx": 0,
                    "version": ver,
                },
                "status": "Err",
            })

    fields = [
        FieldSpec("req_id", SemanticDim.OPAQUE_ID, "in"),
        FieldSpec("limit", SemanticDim.QUOTA_COUNT, "in"),
        FieldSpec("reserved", SemanticDim.QUOTA_COUNT, "pre_state"),
        FieldSpec("committed", SemanticDim.QUOTA_COUNT, "pre_state"),
        FieldSpec("reserved", SemanticDim.QUOTA_COUNT, "post_state"),
        FieldSpec("committed", SemanticDim.QUOTA_COUNT, "post_state"),
        FieldSpec("state", SemanticDim.STATE_ENUM, "pre_state"),
        FieldSpec("state", SemanticDim.STATE_ENUM, "post_state"),
        FieldSpec("buf_len", SemanticDim.INDEX_LEN, "in"),
        FieldSpec("buf_len", SemanticDim.INDEX_LEN, "out"),
        FieldSpec("cursor_idx", SemanticDim.INDEX_LEN, "out"),
        FieldSpec("handle_gen", SemanticDim.HANDLE_GEN, "in"),
        FieldSpec("slot_gen", SemanticDim.HANDLE_GEN, "in"),
        FieldSpec("version", SemanticDim.VERSION_EPOCH, "pre_state"),
        FieldSpec("version", SemanticDim.VERSION_EPOCH, "post_state"),
    ]

    miner = DynamicInvariantMiner(min_support=20, min_distinct=2, max_postconditions=16)
    mined = miner.mine_postconditions(fields, samples)
    found_ids = {m.template_id for m in mined}
    expected_ids = {
        "T11_QuotaCeiling",
        "T2_TransferConservation",
        "T6_ErrRollbackAtomicity",
        "T9_IndexSafetyMargin",
        "T10_HandleGenMatch",
        "T5_LegalStateDAG",
        "T8_LengthStepBound",
        "T12_MonotonicVersion",
    }
    missing = expected_ids - found_ids
    assert not missing, f"Missing expected template families: {missing} (got {found_ids})"
    for m in mined:
        print(f"  - [{m.template_id:<25}] {m.keel_expr}")


if __name__ == "__main__":
    run_suite_1_why3_closed_loop()
    run_suite_2_predictive_deadlock()
    run_suite_3_predictive_async_toctou()
    run_suite_4_multi_domain_templates()
    print("\nALL 4 RFC-0012 OBSERVABILITY-GUIDED HUNTING SUITES PASSED.")
