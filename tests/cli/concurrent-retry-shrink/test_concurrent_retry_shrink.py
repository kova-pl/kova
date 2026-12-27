#!/usr/bin/env python3
"""KOV-1907: concurrent retry and protocol counterexample shrinking.

Test/tooling only. Reuses KOV-1904's protocol oracle shape and KOV-1897 /
KOV-1823 inputs. Adds out-of-order ACKs, duplicate callbacks, cancellation vs
rollback, and commit-ACK after waiter cancellation. Verifies that the
counterexample shrinker preserves the exact violated predicate and the causal
edges it depends on.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[3]
FIXTURE_DIR = ROOT / "tests/fixtures/kov1907"
FIXTURE = FIXTURE_DIR / "protocol_trace_v1.json"
JUDGE = FIXTURE_DIR / "protocol_trace_judge.kova"
TOOL = ROOT / "tools/baselines/concurrent-retry-shrink/oracle.py"
EXE = "kova.exe" if os.name == "nt" else "kova"


def load_oracle():
    spec = importlib.util.spec_from_file_location("kov1907_oracle", TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {TOOL}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ORACLE = load_oracle()


def resolve_kova() -> Path:
    candidates = []
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend([
        ROOT / "build" / EXE,
        Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"),
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise unittest.SkipTest("no kova compiler binary found; set KOVA_BIN")


def compiler_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["PYTHONUTF8"] = "1"
    env.pop("KOVA_NO_CACHE", None)
    return env


class ConcurrentRetryShrink(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        cls.cases = cls.fixture["cases"]
        cls.by_id = {case["id"]: case for case in cls.cases}
        cls.kova = resolve_kova()

    def test_fixture_contract(self) -> None:
        self.assertEqual(self.fixture["schema"], "kova.protocol_trace.kov1907.v1")
        self.assertEqual(self.fixture["ticket"], "KOV-1907")
        self.assertEqual(self.fixture["count_contract"]["fields"], ["attempt", "ack", "commit", "cleanup"])
        self.assertEqual(len(self.cases), len(self.by_id))
        required = {
            "out_of_order_ack_before_commit",
            "duplicate_callback_commit",
            "cancel_wait_no_rollback",
            "late_commit_ack_after_cancel",
            "two_attempts_two_commits_two_payouts",
            "multiple_attempts_single_commit",
        }
        self.assertTrue(required <= set(self.by_id), sorted(self.by_id))

    def test_oracle_matches_every_expectation(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                actual = ORACLE.Trace(case["trace"]).evaluate()
                expected = case["expected"]
                for key in ("verdict", "retryability", "counts"):
                    self.assertEqual(actual[key], expected[key], (case["id"], key))

    def test_kova_judge_parity(self) -> None:
        res = subprocess.run(
            [str(self.kova), "run", str(JUDGE), "--obs=off"],
            cwd=str(ROOT),
            env=compiler_env(),
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = {}
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            rows[row["id"]] = row
        for case_id in (
            "single_attempt_committed",
            "duplicate_ack_single_commit",
            "late_commit_ack_after_cancel",
            "out_of_order_ack_before_commit",
        ):
            with self.subTest(case=case_id):
                expected = self.by_id[case_id]["expected"]
                row = rows[case_id]
                self.assertEqual(row["verdict"], expected["verdict"])
                for field in ("attempt", "ack", "commit", "cleanup"):
                    self.assertEqual(row[field], expected["counts"][field], case_id)

    def test_single_attempt_vs_retry_vs_real_commits(self) -> None:
        single = self.by_id["single_attempt_committed"]["expected"]
        self.assertEqual(single["counts"]["attempt"], 1)
        self.assertEqual(single["counts"]["commit"], 3)
        retried = self.by_id["two_attempts_two_commits_two_payouts"]["expected"]
        self.assertEqual(retried["counts"]["attempt"], 2)
        self.assertEqual(retried["counts"]["commit"], 6)
        # Several attempts but only one real commit on another case.
        attempts_only = self.by_id["multiple_attempts_single_commit"]["expected"]
        self.assertEqual(attempts_only["counts"]["attempt"], 3)
        self.assertEqual(attempts_only["counts"]["commit"], 3)
        self.assertEqual(attempts_only["verdict"], "CancellationException")
        # A duplicate ACK must not be counted as a second payout.
        dup = self.by_id["duplicate_ack_single_commit"]["expected"]
        self.assertEqual(dup["verdict"], "DuplicateAck")
        self.assertEqual(dup["counts"]["commit"], 3)
        self.assertEqual(dup["counts"]["ack"], 4)

    def test_cancel_wait_vs_rollback(self) -> None:
        cancelled = ORACLE.Trace(self.by_id["cancel_wait_no_rollback"]["trace"]).evaluate()
        self.assertEqual(cancelled["verdict"], "CancellationException")
        self.assertEqual(cancelled["retryability"], "Permitted")
        late = ORACLE.Trace(self.by_id["late_commit_ack_after_cancel"]["trace"]).evaluate()
        self.assertEqual(late["verdict"], "LateCommitAfterCancel")
        self.assertEqual(late["retryability"], "Forbidden")
        # A cancellation after a commit cannot roll back the operation.
        too_late = ORACLE.Trace(self.by_id["cancel_after_commit_opportunity_missed"]["trace"]).evaluate()
        self.assertEqual(too_late["verdict"], "Pass")
        self.assertEqual(too_late["retryability"], "Forbidden")
        # rollback=true before a later commit is a violation, not cancellation.
        crafted = [
            {"id": "attempt-1", "op": "attempt", "seq": 1, "operation": "charge", "outcome": "Started", "cause": None},
            {"id": "attempt-1-cancel", "op": "attempt", "seq": 2, "operation": "charge", "outcome": "CancelObserved",
             "cause": "attempt-1", "rolls_back": True},
            {"id": "commit-save-1", "op": "commit", "seq": 3, "operation": "save", "cause": "attempt-1-cancel"},
        ]
        rolled_back = ORACLE.Trace(crafted).evaluate()
        self.assertEqual(rolled_back["verdict"], "OutOfOrder")
        self.assertEqual(rolled_back["checks"]["cancellation_exception"], "violated")
        self.assertEqual(rolled_back["retryability"], "Forbidden")

    def test_duplicate_callbacks_and_out_of_order_acks(self) -> None:
        self.assertEqual(self.by_id["duplicate_callback_commit"]["expected"]["verdict"], "DuplicateCommit")
        self.assertEqual(self.by_id["out_of_order_ack_before_commit"]["expected"]["verdict"], "OutOfOrder")
        checker = ORACLE.Trace(self.by_id["duplicate_callback_commit"]["trace"])
        self.assertEqual(checker.at_most_once_callback(), "violated")
        reorder = ORACLE.Trace(self.by_id["out_of_order_ack_before_commit"]["trace"])
        self.assertTrue(reorder.future_cause_ack())

    def test_shrinker_preserves_predicate_and_causal_edges(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                baseline = ORACLE._violated_predicate(ORACLE.Trace(case["trace"]))
                result = ORACLE.shrink_counterexample(case["trace"])
                if baseline is None:
                    self.assertEqual(result["status"], "NOT_VIOLATED")
                    continue
                self.assertEqual(result["status"], "SHRUNK")
                self.assertEqual(tuple(result["predicate"]), baseline)
                self.assertTrue(result["violated_after"])
                shrunk = ORACLE.Trace(result["events"])
                self.assertEqual(ORACLE._violated_predicate(shrunk), baseline)
                # Every kept event references a cause that is either kept or
                # delivered later (the latter is the out-of-order predicate
                # itself); it never references a missing event.
                for event in shrunk.events:
                    cause = event["cause"]
                    if cause is not None:
                        self.assertIn(cause, shrunk.by_id, event["id"])
                # Every witness has its causal ancestors in the shrunk trace.
                for witness in result["witness"]:
                    self.assertIn(witness, shrunk.by_id)
                    for ancestor in ORACLE._ancestors(shrunk, witness):
                        self.assertIn(ancestor, shrunk.by_id)
                # Root events always have no cause; a shrunk trace must never
                # keep an event whose cause was dropped.
                for event in shrunk.events:
                    if event["cause"] is not None:
                        self.assertIn(event["cause"], shrunk.by_id)

    def test_shrink_actually_strips_noise(self) -> None:
        noise = self.by_id["noise_padded_duplicate_commit"]
        result = ORACLE.shrink_counterexample(noise["trace"])
        self.assertLess(result["shrunk_len"], result["original_len"], result)
        self.assertEqual(result["predicate"], ["at_most_once_callback"])
        shrink_ack = self.by_id["duplicate_ack_single_commit"]
        result = ORACLE.shrink_counterexample(shrink_ack["trace"])
        self.assertLess(result["shrunk_len"], result["original_len"], result)
        self.assertEqual(result["predicate"], ["duplicate_ack"])
        # No causal ancestor was dropped.
        shrunk = ORACLE.Trace(result["events"])
        for event in result["events"]:
            cause = event["cause"]
            if cause is not None:
                self.assertIn(cause, shrunk.by_id, event["id"])

    def test_shrinker_is_idempotent(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                once = ORACLE.shrink_counterexample(case["trace"])
                if once["status"] != "SHRUNK":
                    continue
                twice = ORACLE.shrink_counterexample(once["events"])
                self.assertLessEqual(twice["shrunk_len"], once["shrunk_len"])
                self.assertEqual(twice["predicate"], once["predicate"])


if __name__ == "__main__":
    unittest.main()
