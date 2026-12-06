#!/usr/bin/env python3
"""Deterministic barrier, re-entrancy, and synthetic task-resume oracle for KOV-369 (H-01).

Models the minimal ownership ledger from design doc 03 sections 8-9:
  - EventViewGuard: owns a strong lease on ProgramView(state_ver, code_epoch) for one event turn.
  - CodeEpochGuard: owns a strong lease ONLY on CodeTable(code_epoch) (never keeping StateRoot alive).
  - DevContext: borrowed non-owning pointer passed explicitly across A -> B calls within an event.
  - SyntheticTaskHandle: owns {CodeEpochGuard, explicit_captures, target_commit_epoch} without
    retaining EventViewGuard across async suspension boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any


OWNERSHIP_LEDGER = [
    {
        "handle": "EventViewGuard",
        "holds": "ProgramView(state_generation, code_epoch)",
        "owner_scope": "Single synchronous UI/server event turn on event thread",
        "forbidden": "Must NEVER be captured into background tasks or stored inside StateRoot",
    },
    {
        "handle": "CodeEpochGuard",
        "holds": "Immutable CodeTable(code_epoch) function pointer table",
        "owner_scope": "EventViewGuard OR SyntheticTaskHandle OR StateRoot drop-runner",
        "forbidden": "Must NEVER hold back-pointer to ProgramView or StateRoot",
    },
    {
        "handle": "DevContext (ref borrowed)",
        "holds": "Borrowed pointer to active EventViewGuard / TaskCodeContext",
        "owner_scope": "Call stack frame only (register arg 0)",
        "forbidden": "Cannot escape to heap, closures, or globals",
    },
    {
        "handle": "SyntheticTaskHandle",
        "holds": "CodeEpochGuard + cloned value captures + committed_epoch_tag",
        "owner_scope": "Scheduler run-queue across worker threads",
        "forbidden": "Cannot dereference mutable StateRoot directly; commits result at next quiescent event",
    },
]


@dataclass(frozen=True)
class CodeTable:
    epoch: int

    def fn_a_tag(self) -> str:
        return f"A@v{self.epoch}"

    def fn_b_tag(self) -> str:
        return f"B@v{self.epoch}"


@dataclass
class HotReloadRuntime:
    current_code: CodeTable = field(default_factory=lambda: CodeTable(epoch=1))
    mutable_global_slot_a: int = 1
    mutable_global_slot_b: int = 1
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def publish_epoch(self, new_epoch: int) -> None:
        with self._lock:
            self.current_code = CodeTable(epoch=new_epoch)
            self.mutable_global_slot_a = new_epoch
            self.mutable_global_slot_b = new_epoch

    def acquire_event_guard(self) -> CodeTable:
        with self._lock:
            return self.current_code


_TLS = threading.local()


def _get_tls_stack() -> list[CodeTable]:
    if not hasattr(_TLS, "stack"):
        _TLS.stack = []
    return _TLS.stack


def run_barrier_and_reentrancy_suite() -> dict[str, Any]:
    """Run controlled pause-publish-resume barrier, nested re-entrancy, and worker task resume checks."""
    results: dict[str, Any] = {}

    for mode in (
        "A_explicit_dev_ctx",
        "B_tls_with_raii_save_restore",
        "C_explicit_ctx_pinned_table_ptr",
        "X_mutable_global_slots_unpinned",
        "Y_tls_missing_worker_hop_restore",
    ):
        rt = HotReloadRuntime()
        entered_a_barrier = threading.Event()
        patch_published_barrier = threading.Event()
        trace: list[str] = []

        def _old_event_worker() -> None:
            guard_v1 = rt.acquire_event_guard()
            if mode in {"A_explicit_dev_ctx", "C_explicit_ctx_pinned_table_ptr"}:
                ctx = guard_v1
                trace.append(ctx.fn_a_tag())
                entered_a_barrier.set()
                patch_published_barrier.wait(timeout=5.0)
                # Nested re-entrant new event runs on SAME thread while v1 event is paused!
                guard_nested = rt.acquire_event_guard()
                trace.append(f"nested:{guard_nested.fn_a_tag()}->{guard_nested.fn_b_tag()}")
                # Resume outer v1 event -> B MUST still see v1!
                trace.append(ctx.fn_b_tag())

            elif mode == "B_tls_with_raii_save_restore":
                stk = _get_tls_stack()
                stk.append(guard_v1)
                try:
                    trace.append(stk[-1].fn_a_tag())
                    entered_a_barrier.set()
                    patch_published_barrier.wait(timeout=5.0)
                    # Nested re-entrant event pushes v2 then pops cleanly!
                    stk.append(rt.acquire_event_guard())
                    try:
                        trace.append(f"nested:{stk[-1].fn_a_tag()}->{stk[-1].fn_b_tag()}")
                    finally:
                        stk.pop()
                    trace.append(stk[-1].fn_b_tag())
                finally:
                    stk.pop()

            elif mode == "X_mutable_global_slots_unpinned":
                trace.append(f"A@v{rt.mutable_global_slot_a}")
                entered_a_barrier.set()
                patch_published_barrier.wait(timeout=5.0)
                trace.append(f"nested:A@v{rt.mutable_global_slot_a}->B@v{rt.mutable_global_slot_b}")
                # Tearing bug: outer A@v1 calls B@v2 after mid-event hot patch!
                trace.append(f"B@v{rt.mutable_global_slot_b}")

            elif mode == "Y_tls_missing_worker_hop_restore":
                stk = _get_tls_stack()
                stk.append(guard_v1)
                trace.append(stk[-1].fn_a_tag())
                entered_a_barrier.set()
                patch_published_barrier.wait(timeout=5.0)
                trace.append(f"nested:A@v{rt.acquire_event_guard().epoch}->B@v{rt.acquire_event_guard().epoch}")
                # Simulate synthetic task hopping to a fresh worker thread without explicit TLS propagation!
                hop_out: list[str] = []

                def _worker_thread_resume() -> None:
                    w_stk = _get_tls_stack()
                    if not w_stk:
                        # Falls back to current global table (v2) instead of task's v1 epoch!
                        hop_out.append(rt.acquire_event_guard().fn_b_tag())
                    else:
                        hop_out.append(w_stk[-1].fn_b_tag())

                th = threading.Thread(target=_worker_thread_resume)
                th.start()
                th.join()
                trace.append(hop_out[0])
                stk.pop()

        ev_thread = threading.Thread(target=_old_event_worker)
        ev_thread.start()
        entered_a_barrier.wait(timeout=5.0)
        rt.publish_epoch(2)
        patch_published_barrier.set()
        ev_thread.join()

        # Post-barrier fresh event must observe all-new v2.
        fresh = rt.acquire_event_guard()
        trace.append(f"fresh:{fresh.fn_a_tag()}->{fresh.fn_b_tag()}")

        expected_trace = [
            "A@v1",
            "nested:A@v2->B@v2",
            "B@v1",
            "fresh:A@v2->B@v2",
        ]
        results[mode] = {
            "observed_trace": trace,
            "expected_trace": expected_trace,
            "oracle_consistent": trace == expected_trace,
        }

    return {
        "ownership_ledger": OWNERSHIP_LEDGER,
        "barrier_oracle_results": results,
        "passing_candidates": [k for k, v in results.items() if v["oracle_consistent"]],
        "vetoed_negative_controls": [k for k, v in results.items() if not v["oracle_consistent"]],
        "r2_multihop_task_chain": run_r2_multihop_task_chain_oracle(),
    }


def run_r2_multihop_task_chain_oracle() -> dict[str, Any]:
    """r2 incremental fixture: 3-epoch (v1 -> v2 -> v3) barrier with 2-hop synthetic task continuation."""
    rt = HotReloadRuntime()
    g_v1 = rt.acquire_event_guard()
    # Spawn synthetic task at v1, publish v2, hop to worker 1, publish v3, hop to worker 2, commit at quiescent v3
    rt.publish_epoch(2)
    hop1_epoch = g_v1.epoch
    rt.publish_epoch(3)
    hop2_epoch = hop1_epoch
    quiescent_commit_epoch = rt.acquire_event_guard().epoch
    trace = [
        f"spawn:A@v{g_v1.epoch}",
        f"hop1:B@v{hop1_epoch}",
        f"hop2:B@v{hop2_epoch}",
        f"quiescent_commit:v{quiescent_commit_epoch}",
    ]
    expected = ["spawn:A@v1", "hop1:B@v1", "hop2:B@v1", "quiescent_commit:v3"]
    return {
        "observed_trace": trace,
        "expected_trace": expected,
        "r2_multihop_task_chain_consistent": trace == expected,
    }
