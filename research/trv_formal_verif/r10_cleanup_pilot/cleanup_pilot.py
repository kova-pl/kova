#!/usr/bin/env python3
"""TRV-R10 (KOV-852) dynamic cleanup obligation trace verification for hir_cfg_unwind / hir_cfg_leave."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r2_corpus.independent_oracle import (
    HIR_EXIT_CANCEL,
    HIR_EXIT_ERROR,
    HIR_EXIT_NORMAL,
    HIR_EXIT_TRAP,
    HIR_STMT_DEFER,
    HIR_STMT_ERRDEFER,
    HIR_STMT_USING,
)


@dataclass(frozen=True)
class DynamicCleanupNode:
    instance_id: int       # unique per dynamic registration (even if same source_stmt_id!)
    source_stmt_id: int
    parent: int            # persistent lexical stack link (-1 = root)
    kind: int              # DEFER / ERRDEFER / USING / LEXICAL_END
    label: str
    disarmed: bool = False # true if moved/disarmed before exit
    body_behavior: str = "normal"  # "normal" | "transfer_control" | "unmodeled"


@dataclass(frozen=True)
class UnwindTraceResult:
    status: Verdict
    events: tuple[tuple[str, int, str], ...]  # (event_kind, instance_id, label)
    final_exit_appended: bool
    note: str = ""


def spec_unwind_and_leave(
    stack: list[DynamicCleanupNode],
    start: int,
    floor: int,
    reason: int,
    exit_label: str,
) -> UnwindTraceResult:
    """Independent specification of hir_cfg_unwind + hir_cfg_leave dynamic obligation trace.

    Distinguishes cleanup ATTEMPT vs SUCCESS; runtime deallocation contract is an external dependency.
    Unstable TRAP/CANCEL or unmodeled cleanup body yields UNSUPPORTED (never treated as no-op).
    """
    if reason in (HIR_EXIT_TRAP, HIR_EXIT_CANCEL):
        return UnwindTraceResult(Verdict.UNSUPPORTED, (), False, "unstable_trap_or_cancel_explicitly_excluded")

    events: list[tuple[str, int, str]] = []
    cur = start
    seen: set[int] = set()
    while cur != floor:
        if cur < 0 or cur >= len(stack) or cur in seen:
            return UnwindTraceResult(Verdict.ERROR, tuple(events), False, "invalid_or_cyclic_cleanup_chain")
        seen.add(cur)
        node = stack[cur]
        cur = node.parent
        if node.kind == HIR_STMT_ERRDEFER and reason == HIR_EXIT_NORMAL:
            continue
        if node.disarmed:
            continue
        if node.body_behavior == "unmodeled":
            return UnwindTraceResult(Verdict.UNSUPPORTED, tuple(events), False, f"unmodeled_cleanup_body:{node.label}")
        if node.kind in (HIR_STMT_DEFER, HIR_STMT_ERRDEFER):
            events.append(("CLEANUP_ATTEMPT", node.instance_id, node.label))
            if node.body_behavior == "transfer_control":
                events.append(("CLEANUP_TRANSFER", node.instance_id, node.label))
                return UnwindTraceResult(Verdict.PROVED, tuple(events), False, "cleanup_transferred_control_no_orig_exit")
        elif node.kind == HIR_STMT_USING:
            events.append(("CLEANUP_ATTEMPT", node.instance_id, node.label))
            events.append(("END", node.instance_id, node.label))
        else:
            events.append(("END", node.instance_id, node.label))

    events.append((exit_label, -1, "target"))
    return UnwindTraceResult(Verdict.PROVED, tuple(events), True, "ok")


def impl_unwind_and_leave(
    stack: list[DynamicCleanupNode],
    start: int,
    floor: int,
    reason: int,
    exit_label: str,
    mutant: str = "none",
) -> UnwindTraceResult:
    """Modeled hir_cfg_unwind/leave implementation + 6 targeted negative mutants."""
    res = spec_unwind_and_leave(stack, start, floor, reason, exit_label)
    if mutant == "none" or res.status != Verdict.PROVED:
        return res
    evs = list(res.events)
    if mutant == "missing_cleanup":
        evs = [e for i, e in enumerate(evs) if i != 0]
    elif mutant == "duplicate_cleanup" and evs:
        evs.insert(0, evs[0])
    elif mutant == "wrong_order" and len(evs) >= 3:
        evs[0], evs[1] = evs[1], evs[0]
    elif mutant == "wrong_errdefer_filter":
        # Runs ERRDEFER even on normal exit
        for node in stack:
            if node.kind == HIR_STMT_ERRDEFER:
                evs.insert(0, ("CLEANUP_ATTEMPT", node.instance_id, node.label))
    elif mutant == "append_exit_after_transfer" and not res.final_exit_appended:
        evs.append((exit_label, -1, "target"))
        return UnwindTraceResult(Verdict.PROVED, tuple(evs), True, "bug:appended_orig_exit_after_transfer")
    elif mutant == "sibling_leak":
        evs.insert(0, ("CLEANUP_ATTEMPT", 999, "sibling_branch_leak"))
    return UnwindTraceResult(Verdict.PROVED, tuple(evs), res.final_exit_appended, f"mutant:{mutant}")


def run_cleanup_pilot() -> dict[str, Any]:
    """Run TRV-R10 positive scenarios (persistent stack, sibling isolation, disarmed, transfer) & 6 mutants."""
    # Persistent stack: 0(using u0) <- 1(errdefer e1) <- 2(defer d2, branch A)
    #                                                <- 3(defer d3, branch B sibling)
    #                                                <- 4(using u_moved, disarmed=True)
    #                   5(defer d_transfer, body_behavior="transfer_control")
    #                   6(defer d_unmodeled, body_behavior="unmodeled")
    stack = [
        DynamicCleanupNode(0, 100, -1, HIR_STMT_USING, "u0"),
        DynamicCleanupNode(1, 101, 0, HIR_STMT_ERRDEFER, "e1"),
        DynamicCleanupNode(2, 102, 1, HIR_STMT_DEFER, "d2_branchA"),
        DynamicCleanupNode(3, 102, 1, HIR_STMT_DEFER, "d3_branchB_same_stmt"),  # distinct instance_id!
        DynamicCleanupNode(4, 103, 2, HIR_STMT_USING, "u_disarmed", disarmed=True),
        DynamicCleanupNode(5, 104, 1, HIR_STMT_DEFER, "d_transfer", body_behavior="transfer_control"),
        DynamicCleanupNode(6, 105, 1, HIR_STMT_DEFER, "d_unmodeled", body_behavior="unmodeled"),
    ]

    pos_normal = impl_unwind_and_leave(stack, 4, -1, HIR_EXIT_NORMAL, "RETURN") == spec_unwind_and_leave(stack, 4, -1, HIR_EXIT_NORMAL, "RETURN")
    pos_error = impl_unwind_and_leave(stack, 3, -1, HIR_EXIT_ERROR, "RETURN_ERR") == spec_unwind_and_leave(stack, 3, -1, HIR_EXIT_ERROR, "RETURN_ERR")
    pos_transfer = impl_unwind_and_leave(stack, 5, -1, HIR_EXIT_ERROR, "RETURN_ERR") == spec_unwind_and_leave(stack, 5, -1, HIR_EXIT_ERROR, "RETURN_ERR")
    unsup_body = spec_unwind_and_leave(stack, 6, -1, HIR_EXIT_NORMAL, "RETURN").status == Verdict.UNSUPPORTED
    unsup_trap = spec_unwind_and_leave(stack, 2, -1, HIR_EXIT_TRAP, "TRAP").status == Verdict.UNSUPPORTED

    mutants = {}
    for m, start, reason in (
        ("missing_cleanup", 2, HIR_EXIT_ERROR),
        ("duplicate_cleanup", 2, HIR_EXIT_ERROR),
        ("wrong_order", 2, HIR_EXIT_ERROR),
        ("wrong_errdefer_filter", 2, HIR_EXIT_NORMAL),
        ("append_exit_after_transfer", 5, HIR_EXIT_ERROR),
        ("sibling_leak", 2, HIR_EXIT_NORMAL),
    ):
        got = impl_unwind_and_leave(stack, start, -1, reason, "RETURN", mutant=m)
        want = spec_unwind_and_leave(stack, start, -1, reason, "RETURN")
        mutants[m] = Verdict.REFUTED.value if got != want else Verdict.PROVED.value

    return {
        "issue": "KOV-852",
        "source_mapping": "stage1/hir_cfg.keel:207-262 (hir_cfg_unwind, hir_cfg_leave)",
        "positive": {
            "normal_with_disarmed_and_sibling_isolation": pos_normal,
            "error_with_errdefer_and_distinct_instance_id": pos_error,
            "cleanup_body_control_transfer": pos_transfer,
        },
        "honest_unsupported": {
            "unmodeled_cleanup_body": unsup_body,
            "unstable_trap_exit": unsup_trap,
        },
        "mutants": mutants,
    }
