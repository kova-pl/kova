#!/usr/bin/env python3
"""Generate the KOV-1909 declarative snapshot pairs from the fixture matrix."""

from __future__ import annotations

import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
BASE = {
    "schema": "kova.substitutability.snapshot.v1",
    "version": "KOV-1909 fixtures",
    "target": {"triple": "x86_64-pc-windows-msvc", "pointer_bits": 64, "abi": "sysv"},
}


def decl(**overrides):
    item = {
        "symbol": "domain.item",
        "kind": "fn",
        "signature": "pub fn item(x: i64) -> i64",
        "target": dict(BASE["target"]),
        "params": [{"name": "x", "type": "i64", "mode": "copy"}],
        "effects": {"public_guarantees": [], "inferred_may": []},
        "ownership": {"kind": "value", "is_copy": True, "is_send": True, "is_sync": True},
        "call": {"requires": [], "ensures": [], "errors": []},
        "semantics": {},
    }
    item.update(overrides)
    return item


def snap(*decls):
    return {**BASE, "declarations": list(decls), "perf_hints": []}


def write_pair(case_id, before, after):
    (HERE / f"{case_id}.before.json").write_bytes((json.dumps(before, indent=2) + "\n").encode("utf-8"))
    (HERE / f"{case_id}.after.json").write_bytes((json.dumps(after, indent=2) + "\n").encode("utf-8"))


def fixture_pairs():
    pairs = {}
    pairs["snapshot-borrow-equivalent-return"] = (
        snap(decl(symbol="domain.SnapshotOwner.poll",
                  signature="pub fn poll(self, s: Snapshot) -> Result[Snapshot, PollErr]",
                  params=[{"name": "s", "type": "Snapshot", "mode": "copy"}],
                  ownership={"kind": "value", "is_copy": False},
                  effects={"public_guarantees": []},
                  call={"requires": [], "ensures": [], "errors": ["PollErr"]},
                  semantics={"lifecycle": "snapshot", "scope": "declared"})),
        snap(decl(symbol="domain.SnapshotOwner.poll",
                  signature="pub fn poll(self, s: Snapshot) -> Result[Snapshot, PollErr]",
                  params=[{"name": "s", "type": "Snapshot", "mode": "borrow"}],
                  ownership={"kind": "value", "is_copy": False},
                  effects={"public_guarantees": []},
                  call={"requires": [], "ensures": [], "errors": ["PollErr"]},
                  semantics={"lifecycle": "snapshot", "scope": "declared"})),
    )
    pairs["query-borrow-to-close"] = (
        snap(decl(symbol="domain.Handle.inspect",
                  signature="pub fn inspect(self, h: Handle) -> Result[i64, HandleErr]",
                  params=[{"name": "h", "type": "Handle", "mode": "borrow"}],
                  ownership={"kind": "unique", "is_unique": True},
                  call={"requires": [], "ensures": [], "errors": ["HandleErr"]},
                  semantics={"lifecycle": "query", "query_or_close": "query"})),
        snap(decl(symbol="domain.Handle.inspect",
                  signature="pub fn inspect(self, h: Handle) -> Result[i64, HandleErr]",
                  params=[{"name": "h", "type": "Handle", "mode": "borrow"}],
                  ownership={"kind": "unique", "is_unique": True},
                  call={"requires": [], "ensures": [], "errors": ["HandleErr"]},
                  semantics={"lifecycle": "close", "query_or_close": "close"})),
    )
    pairs["fail-return-to-drop"] = (
        snap(decl(symbol="domain.Handle.consume",
                  signature="pub fn consume(self, h: Handle) -> Result[i64, CloseErr]",
                  params=[{"name": "h", "type": "Handle", "mode": "borrow"}],
                  ownership={"kind": "unique", "is_unique": True},
                  call={"requires": [], "ensures": [], "errors": ["CloseErr"]},
                  semantics={"failure_policy": "return_on_failure"},
                  fail_return_smoke="return_handle")),
        snap(decl(symbol="domain.Handle.consume",
                  signature="pub fn consume(self, h: Handle) -> Result[i64, CloseErr]",
                  params=[{"name": "h", "type": "Handle", "mode": "borrow"}],
                  ownership={"kind": "unique", "is_unique": True},
                  call={"requires": [], "ensures": [], "errors": ["CloseErr"]},
                  semantics={"failure_policy": "drop_on_failure"},
                  fail_return_smoke="drop")),
    )
    pairs["phase-timeout-to-total-deadline"] = (
        snap(decl(symbol="domain.Bus.run",
                  signature="pub fn run(self, phase: Duration) -> Result[void, Timeout]",
                  call={"requires": [], "ensures": [], "errors": ["Timeout"],
                        "phase_timeout_fraction": 0.1, "deadline_scope": "phase"},
                  semantics={"deadline_scope": "phase"})),
        snap(decl(symbol="domain.Bus.run",
                  signature="pub fn run(self, phase: Duration) -> Result[void, Timeout]",
                  call={"requires": [], "ensures": [], "errors": ["Timeout"],
                        "total_deadline_ms": 2500, "deadline_scope": "total"},
                  semantics={"deadline_scope": "total"})),
    )
    pairs["add-suspension"] = (
        snap(decl(symbol="domain.step",
                  signature="pub fn step(self, x: i64) -> Result[i64, StepErr]",
                  effects={"public_guarantees": ["no_suspend"], "inferred_may": [],
                           "l3_entry_abi": "direct", "may_suspend": False})),
        snap(decl(symbol="domain.step",
                  signature="pub fn step(self, x: i64) -> Result[i64, StepErr]",
                  effects={"public_guarantees": [], "inferred_may": ["may_suspend"],
                           "l3_entry_abi": "resumable_l1_anchored", "may_suspend": True})),
    )
    pairs["widen-error-set"] = (
        snap(decl(symbol="domain.load",
                  signature="pub fn load(self, id: i64) -> Result[i64, LoadErr]",
                  call={"requires": [], "ensures": [], "errors": ["NotFound"]})),
        snap(decl(symbol="domain.load",
                  signature="pub fn load(self, id: i64) -> Result[i64, LoadErr]",
                  call={"requires": [], "ensures": [], "errors": ["NotFound", "PermissionDenied"]})),
    )
    pairs["implementation-only-effect-fact"] = (
        snap(decl(symbol="domain.compute",
                  signature="pub fn compute(self, x: i64) -> i64",
                  effects={"public_guarantees": [], "inferred_may": [],
                           "l3_entry_abi": "direct", "may_suspend": False},
                  impl={"body_digest": "sha256:before"}))
        ,
        snap(decl(symbol="domain.compute",
                  signature="pub fn compute(self, x: i64) -> i64",
                  effects={"public_guarantees": [], "inferred_may": ["may_suspend"],
                           "l3_entry_abi": "direct", "may_suspend": True},
                  impl={"body_digest": "sha256:after"})),
    )
    pairs["incomparable-target-abi"] = (
        snap(decl(symbol="domain.step", signature="pub fn step(self, x: i64) -> i64",
                  effects={"public_guarantees": [], "inferred_may": [], "l3_entry_abi": "direct"},
                  target={"triple": "x86_64-pc-windows-msvc", "pointer_bits": 64, "abi": "msvc"})),
        snap(decl(symbol="domain.step", signature="pub fn step(self, x: i64) -> i64",
                  effects={"public_guarantees": [], "inferred_may": [], "l3_entry_abi": "direct"},
                  target={"triple": "x86_64-pc-linux-gnu", "pointer_bits": 64, "abi": "sysv"})),
    )
    pairs["rfc0059-tightened-input"] = (
        snap(decl(symbol="order.Order.money", signature="pub fn money(self, amount: i64) -> Result[void, OrderErr]",
                  input={"accepts": "amount > 0", "precondition": "amount > 0"})),
        snap(decl(symbol="order.Order.money", signature="pub fn money(self, amount: i64) -> Result[void, OrderErr]",
                  input={"accepts": "amount > 1", "precondition": "amount > 1"})),
    )
    pairs["rfc0059-widened-output"] = (
        snap(decl(symbol="order.Order.handle", signature="pub fn handle(self, id: i64) -> Result[Paid, OrderErr]",
                  output={"produces": ["Paid"], "guarantee": "event advances version"})),
        snap(decl(symbol="order.Order.handle", signature="pub fn handle(self, id: i64) -> Result[Paid, OrderErr]",
                  output={"produces": ["Paid", "Shipped"], "guarantee": "event advances version"})),
    )
    pairs["rfc0059-same-layout-distinct-nominal"] = (
        snap(decl(symbol="order.Order.money", signature="pub fn money(self, amount: Money) -> Result[void, OrderErr]",
                  nominal={"name": "Money", "layout": {"size": 8, "align": 8, "fields": ["minor_units"]}})),
        snap(decl(symbol="order.Order.money", signature="pub fn money(self, amount: Money) -> Result[void, OrderErr]",
                  nominal={"name": "Refund", "layout": {"size": 8, "align": 8, "fields": ["minor_units"]}})),
    )
    pairs["kov2027-aspect-execution-order"] = (
        snap(decl(symbol="aspects.Target.bump",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "return",
                          "derived_fact": "hook_adjusts_offset"})),
        snap(decl(symbol="aspects.Target.bump",
                  aspect={"execution_order": "body_before_hook", "call_count": 1, "error_path": "return",
                          "derived_fact": "hook_adjusts_offset"})),
    )
    pairs["kov2027-aspect-call-count"] = (
        snap(decl(symbol="aspects.Target.count",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "return",
                          "derived_fact": "hook_counts_once"})),
        snap(decl(symbol="aspects.Target.count",
                  aspect={"execution_order": "hook_before_body", "call_count": 2, "error_path": "return",
                          "derived_fact": "hook_counts_twice"})),
    )
    pairs["kov2027-aspect-error-path"] = (
        snap(decl(symbol="aspects.Target.check",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "return"},
                  call={"requires": [], "ensures": [], "errors": ["CheckErr"]})),
        snap(decl(symbol="aspects.Target.check",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "drop"},
                  call={"requires": [], "ensures": [], "errors": ["CheckErr"]})),
    )
    pairs["kov2027-derived-versus-promise"] = (
        snap(decl(symbol="aspects.Target.metrics",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "return",
                          "derived_fact": "cache_slot_a"})),
        snap(decl(symbol="aspects.Target.metrics",
                  aspect={"execution_order": "hook_before_body", "call_count": 1, "error_path": "return",
                          "derived_fact": "cache_slot_b"})),
    )
    pairs["r25-copy-tightened"] = (
        snap(decl(symbol="clone_api.Session", kind="struct", signature="pub struct Session",
                  ownership={"kind": "value", "is_copy": True, "is_send": True, "is_sync": True},
                  clone={"derive": "copy"})),
        snap(decl(symbol="clone_api.Session", kind="struct", signature="pub struct Session",
                  ownership={"kind": "value", "is_copy": False, "is_send": True, "is_sync": True},
                  clone={"derive": "clone"})),
    )
    pairs["r25-clone-condition-changed"] = (
        snap(decl(symbol="clone_api.Session.clone", signature="pub fn clone(self, s: Session) -> Session",
                  clone={"condition": "T: Clone", "success": "independent_copy", "failure": "none"})),
        snap(decl(symbol="clone_api.Session.clone", signature="pub fn clone(self, s: Session) -> Session",
                  clone={"condition": "T: Clone + Send", "success": "independent_copy", "failure": "reject"})),
    )
    pairs["r25-layout-cost-hint"] = (
        snap(decl(symbol="clone_api.Session.encode", signature="pub fn encode(self, s: Session) -> i64",
                  layout={"size": 8, "align": 8},
                  cost={"bytes": 8, "allocs": 0},
                  impl={"body_digest": "sha256:old"},
                  effects={"public_guarantees": [], "inferred_may": [], "l3_entry_abi": "direct"})),
        snap(decl(symbol="clone_api.Session.encode", signature="pub fn encode(self, s: Session) -> i64",
                  layout={"size": 16, "align": 8},
                  cost={"bytes": 16, "allocs": 0},
                  impl={"body_digest": "sha256:new"},
                  effects={"public_guarantees": [], "inferred_may": [], "l3_entry_abi": "direct"})),
    )
    pairs["refused-identity-rename-call-site-recovery"] = (
        snap(decl(symbol="clone_api.Session.encode", signature="pub fn encode(self, s: Session) -> i64",
                  ownership={"kind": "unique", "is_unique": True, "is_copy": False},
                  call_sites=["src/controller.kova:42", "src/wire.kova:17"],
                  effects={"public_guarantees": [], "inferred_may": []})),
        snap(decl(symbol="clone_api.Session.encode_bytes", signature="pub fn encode_bytes(self, s: Session) -> i64",
                  ownership={"kind": "unique", "is_unique": True, "is_copy": False},
                  call_sites=["src/controller.kova:42"],
                  effects={"public_guarantees": [], "inferred_may": []})),
    )
    return pairs


def main() -> int:
    for case_id, (before, after) in fixture_pairs().items():
        write_pair(case_id, before, after)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
