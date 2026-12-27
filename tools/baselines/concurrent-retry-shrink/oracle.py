#!/usr/bin/env python3
"""KOV-1907: concurrent retry and protocol counterexample shrinking.

Test/tooling only. Extends KOV-1904's protocol oracle with:

  * out-of-order ACKs (`乱序确认`),
  * duplicate callbacks (`重复回调`),
  * cancellation that ends a wait but does NOT roll back the operation,
  * a commit-ACK that arrives after the waiter was cancelled
    (`等待者取消后到达提交确认`).

The oracle distinguishes:
  * single attempt vs multiple attempts vs multiple real commits,
  * cancelling a wait vs rolling back an operation,
  * and never double-counts a duplicate ACK as a second payout.

A counterexample shrinker removes noise events while keeping the exact
violated predicate AND every event that is a causal ancestor of an event the
predicate depends on. It is re-verified by re-classifying the shrunk trace.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any


SCHEMA = "kova.protocol_trace.kov1907.v1"
VERDICTS = (
    "Pass",
    "DuplicateCommit",
    "DuplicateAck",
    "OutOfOrder",
    "LateCommitAfterCancel",
    "Indeterminate",
    "Unknown",
    "CancellationException",
)

RETRYABILITY = {
    "Pass": "Forbidden",
    "DuplicateCommit": "Forbidden",
    "DuplicateAck": "Forbidden",
    "OutOfOrder": "Forbidden",
    "LateCommitAfterCancel": "Forbidden",
    "Indeterminate": "Unknown",
    "Unknown": "Unknown",
    "CancellationException": "Permitted",
}

COMMIT_STATE_ENUM = {"charge": "ChargeCommitState", "callback": "CallbackCommitState"}


class Trace:
    """A protocol trace with stable ids, sequence order and causal edges."""

    def __init__(self, events: list[dict[str, Any]]) -> None:
        ids = [event["id"] for event in events]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate event ids")
        self.events = events
        self.index = {event["id"]: i for i, event in enumerate(events)}
        self.by_id = {event["id"]: event for event in events}

    def count(self, *ops: str) -> int:
        return sum(1 for event in self.events if event["op"] in ops)

    def count_commits(self, operation: str | None = None) -> int:
        return sum(
            1 for event in self.events
            if event["op"] == "commit" and (operation is None or event["operation"] == operation)
        )

    def count_acks(self, operation: str | None = None) -> int:
        return sum(
            1 for event in self.events
            if event["op"] == "ack" and (operation is None or event["operation"] == operation)
        )

    def reaches(self, start: str | None, target: str | None) -> bool:
        if start is None or target is None:
            return False
        cursor: str | None = start
        seen: set[str] = set()
        while cursor is not None:
            if cursor in seen or cursor not in self.by_id:
                return False
            if cursor == target:
                return True
            seen.add(cursor)
            cursor = self.by_id[cursor]["cause"]
        return False

    def causal_links_valid(self) -> bool:
        for i, event in enumerate(self.events):
            cause = event["cause"]
            if i == 0:
                if cause is not None:
                    return False
                continue
            if cause is None or cause not in self.index or self.index[cause] >= i:
                return False
        return True

    def missing_causal_link(self) -> bool:
        """A non-root event with no known ancestor (distinct from out-of-order)."""
        for i, event in enumerate(self.events):
            cause = event["cause"]
            if i == 0:
                if cause is not None:
                    return True
                continue
            if cause is None or cause not in self.index:
                return True
        return False

    def future_cause_ack(self) -> bool:
        """An ACK whose commit ancestor appears later in the trace."""
        for i, event in enumerate(self.events):
            if event["op"] != "ack":
                continue
            cause = event["cause"]
            if cause is not None and cause in self.index and self.index[cause] > i:
                return True
        return False

    def sequence_valid(self) -> bool:
        seqs = [event["seq"] for event in self.events]
        return all(a < b for a, b in zip(seqs, seqs[1:]))

    def commit_state(self, operation: str) -> str:
        event = next(
            (e for e in self.events if e["op"] == "commit" and e["operation"] == operation),
            None,
        )
        if event is None:
            return "not_applicable"
        state = event.get("commit_state")
        if not state:
            return "indeterminate"
        enum = COMMIT_STATE_ENUM.get(operation)
        if enum is not None and state.get("enum") != enum:
            return "unknown"
        if state.get("value") == "CommittedBeforeTimeout":
            return "committed"
        if state.get("value") == "CommitUnknown":
            return "unknown"
        return "invalid_variant"

    # ── checks ──────────────────────────────────────────────────────────
    def save_before_charge(self) -> str:
        save = next((e for e in self.events if e["op"] == "commit" and e["operation"] == "save"), None)
        charge = next((e for e in self.events if e["op"] == "commit" and e["operation"] == "charge"), None)
        if save is None or charge is None:
            return "indeterminate"
        if save["seq"] >= charge["seq"]:
            return "violated"
        return "pass" if self.reaches(charge["id"], save["id"]) else "indeterminate"

    def at_most_once_callback(self) -> str:
        callback_commits = [e for e in self.events if e["op"] == "commit" and e["operation"] == "callback"]
        callback_acks = [e for e in self.events if e["op"] == "ack" and e["operation"] == "callback"]
        if len(callback_commits) > 1 or len(callback_acks) > 1:
            return "violated"
        if len(callback_commits) != 1 or len(callback_acks) != 1:
            return "indeterminate"
        charge_ack = next((e for e in self.events if e["op"] == "ack" and e["operation"] == "charge"), None)
        if charge_ack is None:
            return "indeterminate"
        if not self.reaches(callback_commits[0]["id"], charge_ack["id"]):
            return "indeterminate"
        if not self.reaches(callback_acks[0]["id"], callback_commits[0]["id"]):
            return "indeterminate"
        return "pass"

    def cancellation_exception(self) -> str:
        cancel = next(
            (e for e in self.events if e["op"] == "attempt" and e["outcome"] == "CancelObserved"),
            None,
        )
        if cancel is None:
            return "not_applicable"
        cancel_index = self.index[cancel["id"]]
        # A cancel observed after a commit is too late: the operation already
        # committed and the cancel can no longer cancel it.
        if any(
            e["op"] in ("commit", "ack") and self.index[e["id"]] < cancel_index
            for e in self.events
        ):
            return "not_applicable"
        after = self.events[cancel_index + 1:]
        late = [
            e for e in after
            if e["op"] in ("commit", "ack") and self.reaches(e["id"], cancel["id"])
        ]
        if late:
            # Rolled back or not, a later commit cannot be undone by a cancel.
            return "violated"
        cleanup = next(
            (e for e in self.events if e["op"] == "cleanup" and e["operation"] == cancel["operation"]),
            None,
        )
        if cleanup is not None and not self.reaches(cleanup["id"], cancel["id"]):
            return "indeterminate"
        return "pass"

    def commit_ack_after_cancel(self) -> bool:
        """A commit ACK whose delivery is causally after a waiter cancellation."""
        cancel = next(
            (e for e in self.events
             if e["op"] == "attempt" and e["outcome"] == "CancelObserved"
             and e.get("rolls_back") is not True),
            None,
        )
        if cancel is None:
            return False
        # A commit (or its ACK) delivered after the waiter left, when the
        # waiter did not roll the operation back, is a late commit.
        for event in self.events:
            if event["op"] not in ("commit", "ack"):
                continue
            if self.index[event["id"]] <= self.index[cancel["id"]]:
                continue
            if self.reaches(event["id"], cancel["id"]):
                return True
        return False

    def out_of_order_ack(self) -> bool:
        """An ACK/commit that arrives before its own cause is committed."""
        for i, event in enumerate(self.events):
            if event["op"] != "ack":
                continue
            cause = event["cause"]
            if cause is None or cause not in self.by_id:
                continue
            if self.by_id[cause]["op"] == "commit" and self.index[cause] > i:
                return True
        return False

    def duplicate_ack(self) -> bool:
        acks = [e for e in self.events if e["op"] == "ack"]
        key_seen: dict[tuple[str, str], int] = {}
        for event in acks:
            key = (event["operation"], event.get("commit_id", ""))
            key_seen[key] = key_seen.get(key, 0) + 1
        # A duplicate ACK repeats the same operation+commit evidence.
        return any(count > 1 for count in key_seen.values())

    def judge(self) -> str:
        if not self.sequence_valid():
            return "OutOfOrder"
        if self.missing_causal_link():
            return "Indeterminate"
        if self.future_cause_ack() or self.out_of_order_ack():
            return "OutOfOrder"
        if any(
            e["op"] == "attempt" and e["outcome"] == "CancelObserved" and e.get("rolls_back") is True
            for e in self.events
        ):
            return "OutOfOrder"
        if self.commit_ack_after_cancel():
            return "LateCommitAfterCancel"
        cancellation = self.cancellation_exception()
        if cancellation == "violated":
            return "OutOfOrder"
        callbacks = self.at_most_once_callback()
        save_order = self.save_before_charge()
        if save_order == "violated":
            return "OutOfOrder"
        if callbacks == "violated":
            return "DuplicateCommit"
        if self.duplicate_ack():
            return "DuplicateAck"
        if cancellation == "pass":
            return "CancellationException"
        if save_order == "indeterminate" or callbacks == "indeterminate":
            return "Indeterminate"
        for operation in ("charge", "callback"):
            state = self.commit_state(operation)
            if state in ("indeterminate", "unknown", "invalid_variant"):
                return "Unknown"
        return "Pass"

    def evaluate(self) -> dict[str, Any]:
        verdict = self.judge()
        return {
            "verdict": verdict,
            "retryability": RETRYABILITY[verdict],
            "counts": {
                "attempt": self.count("attempt"),
                "ack": self.count("ack"),
                "commit": self.count("commit"),
                "cleanup": self.count("cleanup"),
            },
            "checks": {
                "save_before_charge": self.save_before_charge(),
                "at_most_once_callback": self.at_most_once_callback(),
                "cancellation_exception": self.cancellation_exception(),
            },
        }


def _violated_predicate(trace: Trace) -> tuple[str, ...] | None:
    """Return the exact violated predicate key, or None when nothing is violated."""
    if not trace.sequence_valid():
        return ("sequence",)
    if trace.missing_causal_link():
        return ("missing_causal_link",)
    if trace.future_cause_ack() or trace.out_of_order_ack():
        return ("out_of_order_ack",)
    if trace.commit_ack_after_cancel():
        return ("commit_ack_after_cancel",)
    if trace.cancellation_exception() == "violated":
        return ("cancellation",)
    if trace.save_before_charge() == "violated":
        return ("save_before_charge",)
    if trace.at_most_once_callback() == "violated":
        return ("at_most_once_callback",)
    if trace.duplicate_ack():
        return ("duplicate_ack",)
    return None


def _ancestors(trace: Trace, event_id: str) -> set[str]:
    out: set[str] = set()
    cursor = trace.by_id[event_id]["cause"]
    while cursor is not None and cursor in trace.by_id and cursor not in out:
        out.add(cursor)
        cursor = trace.by_id[cursor]["cause"]
    return out


def _violating_event_ids(trace: Trace) -> list[str]:
    """Events whose causal closure must be kept to preserve the predicate."""
    predicate = _violated_predicate(trace)
    if predicate is None:
        return []
    return _predicate_witnesses(trace, predicate)


def _predicate_witnesses(trace: Trace, predicate: tuple[str, ...]) -> list[str]:
    """Return the minimal event set the violated predicate depends on."""
    if predicate[0] in ("save_before_charge", "at_most_once_callback"):
        involved = [
            e for e in trace.events
            if e["op"] == "commit" or (e["op"] == "ack" and e["operation"] in ("charge", "callback"))
        ]
        return [e["id"] for e in involved if predicate[0] != "at_most_once_callback"
                or e["operation"] == "callback" or (e["op"] == "ack" and e["operation"] == "charge")]
    if predicate[0] == "duplicate_ack":
        key_counts: dict[tuple[str, str], list[str]] = {}
        for e in trace.events:
            if e["op"] == "ack":
                key_counts.setdefault((e["operation"], e.get("commit_id", "")), []).append(e["id"])
        ids = [i for row in key_counts.values() if len(row) > 1 for i in row]
        # The duplicated ACK is only a violation because its commit happened.
        for event in trace.events:
            if event["op"] == "commit" and event["id"] not in ids:
                if any(trace.reaches(ack_id, event["id"]) for ack_id in ids):
                    ids.append(event["id"])
        return ids
    if predicate[0] in ("out_of_order_ack", "commit_ack_after_cancel"):
        return _violating_event_ids_for_ack(trace, predicate[0])
    if predicate[0] == "cancellation":
        cancel = next(e for e in trace.events if e["op"] == "attempt" and e["outcome"] == "CancelObserved")
        ret = [cancel["id"]]
        ret.extend(e["id"] for e in trace.events[trace.index[cancel["id"]] + 1:] if e["op"] in ("commit", "ack"))
        return ret
    return []


def _violating_event_ids_for_ack(trace: Trace, which: str) -> list[str]:
    ids: list[str] = []
    for event in trace.events:
        if event["op"] != "ack":
            continue
        if which == "out_of_order_ack":
            cause = trace.by_id.get(event["cause"]) if event["cause"] else None
            if cause is not None and trace.index[event["id"]] < trace.index[cause["id"]]:
                ids.extend([event["id"], cause["id"]])
        elif which == "commit_ack_after_cancel":
            cancel = next(
                (e for e in trace.events
                 if e["op"] == "attempt" and e["outcome"] == "CancelObserved"
                 and trace.reaches(event["id"], e["id"])),
                None,
            )
            if cancel is not None and trace.index[event["id"]] > trace.index[cancel["id"]]:
                ids.extend([event["id"], cancel["id"]])
    return ids


def fingerprint_of(predicate: tuple[str, ...]) -> str:
    return hashlib.sha256("|".join(predicate).encode("utf-8")).hexdigest()[:16]


def shrink_counterexample(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Greedily drop events whose removal keeps the exact predicate violated."""
    baseline = _violated_predicate(Trace(events))
    if baseline is None:
        return {
            "status": "NOT_VIOLATED",
            "predicate": None,
            "predicate_fingerprint": None,
            "original_len": len(events),
            "shrunk_len": len(events),
            "stats": {"tests": 0, "rejections": 0, "different_predicate": 0},
            "events": events,
        }
    kept = list(events)
    protected = causal_closure(Trace(kept), _violating_event_ids(Trace(kept)))
    witness = set(_violating_event_ids(Trace(kept)))
    tests = 0
    rejections = 0
    different = 0
    for event in list(events):
        if event["id"] in protected:
            continue
        candidate = [e for e in kept if e["id"] != event["id"]]
        tests += 1
        if not candidate:
            rejections += 1
            continue
        candidate_trace = Trace(candidate)
        # Dropping an ancestor of a still-present event would break the
        # causal graph. Such candidates are rejected as "causal root" drops.
        pred, kept_witness = evaluate_with_witness(candidate)
        if pred is None:
            rejections += 1
            continue
        if pred != baseline:
            different += 1
            rejections += 1
            continue
        kept = candidate
        if kept_witness:
            witness = set(kept_witness)
            trace = Trace(kept)
            protected = causal_closure(trace, kept_witness)
            # Causal validity requires keeping the ancestor closure of every
            # present event, including those that are the dropped root.
            present = {e["id"] for e in kept}
            for event_id in present:
                protected |= _ancestors(trace, event_id)
    final = Trace(kept)
    return {
        "status": "SHRUNK",
        "predicate": list(baseline),
        "predicate_fingerprint": fingerprint_of(baseline),
        "original_len": len(events),
        "shrunk_len": len(kept),
        "stats": {"tests": tests, "rejections": rejections, "different_predicate": different},
        "events": kept,
        "witness": [e["id"] for e in kept if e["id"] in witness],
        "violated_after": _violated_predicate(final) == baseline,
    }


def causal_closure(trace: Trace, event_ids: list[str]) -> set[str]:
    out = set(event_ids)
    for event_id in event_ids:
        out |= _ancestors(trace, event_id)
    return out


def evaluate_with_witness(events: list[dict[str, Any]]) -> tuple[tuple[str, ...] | None, list[str]]:
    if not events:
        return None, []
    trace = Trace(events)
    pred = _violated_predicate(trace)
    if pred is None:
        return None, []
    return pred, _violating_event_ids(trace)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    args = parser.parse_args(argv)
    doc = json.loads(args.fixture.read_text(encoding="utf-8"))
    if doc.get("schema") != SCHEMA:
        print(f"unexpected schema: {doc.get('schema')}", file=sys.stderr)
        return 2
    failures = 0
    for case in doc["cases"]:
        verdict = Trace(case["trace"]).evaluate()
        expected = case["expected"]
        ok = all(verdict[key] == expected[key] for key in ("verdict", "retryability", "counts"))
        if not ok:
            failures += 1
            print(f"MISMATCH {case['id']}: got {verdict} expected {expected}", file=sys.stderr)
        shrink = shrink_counterexample(case["trace"])
        print(json.dumps({"id": case["id"], "verdict": verdict, "shrink": {
            k: shrink[k] for k in ("status", "predicate", "original_len", "shrunk_len", "stats")
        }}, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
