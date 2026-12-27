#!/usr/bin/env python3
"""KOV-1904: same effects must not imply the same business trace.

The suite is test-only. It evaluates the canonical JSON trace fixtures with an
independent Python reference judge, then compares that result with an
executable plain-Kova judge. Neither judge reads EffectMask, ErrorStatus,
@retry, annotation text, or function names.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "tests/fixtures/kov1904"
FIXTURE_PATH = FIXTURE_DIR / "protocol_trace_v1.json"
JUDGE_PATH = FIXTURE_DIR / "protocol_trace_judge.kova"
HANDOFF_PATH = FIXTURE_DIR / "HANDOFF.md"


def find_kova_bin() -> str:
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin and Path(env_bin).is_file():
        return str(Path(env_bin).resolve())
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        candidate = Path(sys.argv[1])
        if candidate.is_file():
            return str(candidate.resolve())
    for relative in (
        "build/win-rel/kova.exe",
        "build/local-dev/kova.exe",
        "build/kova.exe",
        "build/local-dev/kova",
        "build/kova",
    ):
        candidate = ROOT / relative
        if candidate.is_file():
            return str(candidate.resolve())
    raise RuntimeError("kova compiler binary not found; set KOVA_BIN or pass its path")


def consume_compiler_arg() -> None:
    """Accept the CTest-style compiler path without letting unittest parse it as a test name."""
    for index, arg in enumerate(sys.argv[1:], start=1):
        if arg.startswith("-"):
            continue
        candidate = Path(arg)
        if candidate.is_file():
            os.environ.setdefault("KOVA_BIN", str(candidate.resolve()))
            sys.argv.pop(index)
            return


class ReferenceJudge:
    """Small, metadata-blind reference implementation of the fixture contract."""

    def __init__(self, case: dict) -> None:
        self.case = case
        events = case["trace"]
        ids = [event["id"] for event in events]
        if len(ids) != len(set(ids)):
            raise AssertionError(f"{case['id']}: duplicate event ids")
        self.events = events
        self.index = {event["id"]: idx for idx, event in enumerate(events)}
        self.by_id = {event["id"]: event for event in events}

    def count(self, *kinds: str) -> int:
        return sum(1 for event in self.events if event["op"] in kinds)

    def find(self, op: str, operation: str) -> int | None:
        for idx, event in enumerate(self.events):
            if event["op"] == op and event["operation"] == operation:
                return idx
        return None

    def reaches(self, start: str | None, target: str | None) -> bool:
        if start is None or target is None:
            return False
        cursor = start
        seen = set()
        while cursor is not None:
            if cursor in seen or cursor not in self.by_id:
                return False
            if cursor == target:
                return True
            seen.add(cursor)
            cause = self.by_id[cursor]["cause"]
            cursor = cause
        return False

    def causal_links_valid(self) -> bool:
        for idx, event in enumerate(self.events):
            cause = event["cause"]
            if idx == 0:
                if cause is not None:
                    return False
                continue
            if cause is None or cause not in self.index:
                return False
            if self.index[cause] >= idx:
                return False
        return True

    def sequence_valid(self) -> bool:
        seqs = [event["seq"] for event in self.events]
        return all(left < right for left, right in zip(seqs, seqs[1:]))

    def save_before_charge(self) -> str:
        save = self.events[self.find("commit", "save")] if self.find("commit", "save") is not None else None
        charge = self.events[self.find("commit", "charge")] if self.find("commit", "charge") is not None else None
        if save is None or charge is None:
            return "indeterminate"
        if save["seq"] >= charge["seq"]:
            return "violated"
        return "pass" if self.reaches(charge["id"], save["id"]) else "indeterminate"

    def at_most_once_callback(self) -> str:
        callback_commits = [event for event in self.events if event["op"] == "commit" and event["operation"] == "callback"]
        callback_acks = [event for event in self.events if event["op"] == "ack" and event["operation"] == "callback"]
        if len(callback_commits) > 1 or len(callback_acks) > 1:
            return "violated"
        if len(callback_commits) != 1 or len(callback_acks) != 1:
            return "indeterminate"
        charge_ack = next(
            (event for event in self.events if event["op"] == "ack" and event["operation"] == "charge"),
            None,
        )
        if charge_ack is None:
            return "indeterminate"
        callback_commit, callback_ack = callback_commits[0], callback_acks[0]
        if not self.reaches(callback_commit["id"], charge_ack["id"]):
            return "indeterminate"
        if not self.reaches(callback_ack["id"], callback_commit["id"]):
            return "indeterminate"
        return "pass"

    def cancellation_exception(self) -> str:
        cancel = next(
            (event for event in self.events if event["op"] == "attempt" and event["outcome"] == "CancelObserved"),
            None,
        )
        if cancel is None:
            return "not_applicable"
        cancel_index = self.index[cancel["id"]]
        if any(event["op"] in ("commit", "ack") for event in self.events[cancel_index + 1 :]):
            return "violated"
        cleanup = next(
            (
                event
                for event in self.events
                if event["op"] == "cleanup" and event["operation"] == cancel["operation"]
            ),
            None,
        )
        if cleanup is not None and not self.reaches(cleanup["id"], cancel["id"]):
            return "indeterminate"
        return "pass"

    def commit_state(self, operation: str) -> str:
        event = next(
            (event for event in self.events if event["op"] == "commit" and event["operation"] == operation),
            None,
        )
        if event is None:
            return "not_applicable"
        state = event.get("commit_state")
        if not state:
            return "indeterminate"
        expected_enum = {"charge": "ChargeCommitState", "callback": "CallbackCommitState"}.get(operation)
        if expected_enum is not None and state.get("enum") != expected_enum:
            return "unknown"
        if state.get("value") == "CommittedBeforeTimeout":
            return "pass"
        if state.get("value") == "CommitUnknown":
            return "unknown"
        return "invalid_variant"

    def commit_state_or(self, operation: str) -> str:
        state = self.commit_state(operation)
        if state == "not_applicable":
            raise AssertionError(f"{self.case['id']}: missing commit evidence for {operation}")
        return state

    def has_unknown_state(self) -> bool:
        return any(
            self.commit_state(operation) == "unknown" for operation in ("charge", "callback")
        )

    def judge(self) -> str:
        if not self.causal_links_valid():
            return "Indeterminate"
        if not self.sequence_valid():
            return "OutOfOrder"
        cancellation = self.cancellation_exception()
        if cancellation == "violated":
            return "OutOfOrder"
        save_order = self.save_before_charge()
        callback_once = self.at_most_once_callback()
        if save_order == "violated":
            return "OutOfOrder"
        if callback_once == "violated":
            return "DuplicateCommit"
        if cancellation == "pass":
            return "CancellationException"
        if save_order == "indeterminate" or callback_once == "indeterminate":
            return "Indeterminate"
        charge_state = self.commit_state_or("charge")
        callback_state = self.commit_state_or("callback")
        if charge_state in ("indeterminate", "invalid_enum", "invalid_variant"):
            return "Indeterminate"
        if callback_state in ("indeterminate", "invalid_enum", "invalid_variant"):
            return "Indeterminate"
        if self.has_unknown_state():
            return "Unknown"
        return "Pass"

    def check_save_before_charge(self) -> str:
        if not self.causal_links_valid():
            return "indeterminate"
        return self.save_before_charge()

    def check_at_most_once_callback(self) -> str:
        if not self.causal_links_valid():
            return "indeterminate"
        return self.at_most_once_callback()

    def check_cancellation_exception(self) -> str:
        if not self.causal_links_valid():
            return "indeterminate"
        return self.cancellation_exception()

    def evaluate(self) -> dict:
        verdict = self.judge()
        retryability = {
            "Pass": "Forbidden",
            "DuplicateCommit": "Forbidden",
            "OutOfOrder": "Forbidden",
            "Indeterminate": "Unknown",
            "Unknown": "Unknown",
            "CancellationException": "Permitted",
        }[verdict]
        return {
            "id": self.case["id"],
            "verdict": verdict,
            "retryability": retryability,
            "counts": {
                "attempt": self.count("attempt"),
                "ack": self.count("ack"),
                "commit": self.count("commit"),
                "cleanup": self.count("cleanup"),
            },
            "checks": {
                "save_before_charge": self.check_save_before_charge(),
                "at_most_once_callback": self.check_at_most_once_callback(),
                "cancellation_exception": self.check_cancellation_exception(),
            },
        }


class TestKov1904SameEffectBusinessTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.cases = cls.fixture["cases"]
        cls.case_by_id = {case["id"]: case for case in cls.cases}

    def run_judge(self) -> list[dict]:
        env = os.environ.copy()
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["PYTHONUTF8"] = "1"
        result = subprocess.run(
            [find_kova_bin(), "run", str(JUDGE_PATH)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"stdout={result.stdout}\nstderr={result.stderr}")
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        self.assertTrue(lines, f"judge emitted no JSON: stdout={result.stdout}\nstderr={result.stderr}")
        return [json.loads(line) for line in lines]

    def assert_case_matches(self, actual: dict, case: dict) -> None:
        expected = dict(case["expected"])
        actual_body = {key: value for key, value in actual.items() if key != "id"}
        self.assertEqual(actual_body, expected, case["id"])

    def test_fixture_schema_and_scope_guard(self) -> None:
        self.assertEqual(self.fixture["schema"], "kova.protocol_trace.kov1904.v1")
        self.assertEqual(self.fixture["ticket"], "KOV-1904")
        self.assertEqual(self.fixture["base"], "822fd338fe5059e7b0ae246dfe1b9724f45757c0")
        self.assertEqual(self.fixture["operation_local_enums"]["charge"]["name"], "ChargeCommitState")
        self.assertEqual(self.fixture["operation_local_enums"]["callback"]["name"], "CallbackCommitState")
        self.assertEqual(
            set(self.fixture["operation_local_enums"]["charge"]["variants"]),
            {"CommittedBeforeTimeout", "CommitUnknown"},
        )
        self.assertEqual(
            set(self.fixture["operation_local_enums"]["callback"]["variants"]),
            {"CommittedBeforeTimeout", "CommitUnknown"},
        )
        self.assertEqual(self.fixture["count_contract"]["fields"], ["attempt", "ack", "commit", "cleanup"])
        self.assertIn("failure", " ".join(self.fixture["prohibitions"]).lower())
        self.assertIn("EffectMask", " ".join(self.fixture["prohibitions"]))

    def test_json_reference_matches_every_expectation(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                actual = ReferenceJudge(case).evaluate()
                self.assert_case_matches(actual, case)

    def test_kova_judge_parity_for_every_case(self) -> None:
        emitted = self.run_judge()
        by_id = {row["id"]: row for row in emitted}
        self.assertEqual(len(emitted), len(self.cases))
        self.assertEqual(set(by_id), set(self.case_by_id))
        for case_id, case in self.case_by_id.items():
            with self.subTest(case=case_id):
                self.assert_case_matches(by_id[case_id], case)

    def test_identical_effects_and_status_do_not_decide_retry(self) -> None:
        group = {
            case["id"]: case
            for case in self.cases
            if case["effect_mask"] == ["io", "suspend"] and case["error_status"] == "TIMEOUT"
        }
        self.assertGreaterEqual(len(group), 6)
        retries = {
            case_id: ReferenceJudge(case).evaluate()["retryability"]
            for case_id, case in group.items()
        }
        self.assertEqual(retries["baseline_save_before_charge"], "Forbidden")
        self.assertEqual(retries["duplicate_callback_commit_same_mask"], "Forbidden")
        self.assertEqual(retries["out_of_order_charge_same_mask"], "Forbidden")
        self.assertEqual(retries["missing_causal_edge"], "Unknown")
        self.assertEqual(retries["charge_commit_unknown"], "Unknown")
        self.assertEqual(retries["explicit_cancellation_before_commit"], "Permitted")

        # If metadata decided retryability all six would share a verdict.
        self.assertEqual(
            len(set(retries.values())),
            3,
            "identical mask/status should still yield multiple evidence-backed dispositions",
        )

        # Changing only metadata cannot change a verdict. Strip it from every case.
        for case in self.cases:
            metadata_free = {
                key: value
                for key, value in case.items()
                if key not in ("effect_mask", "error_status", "retry_annotation")
            }
            sanitized = ReferenceJudge(metadata_free).evaluate()
            self.assert_case_matches(sanitized, case)

    def test_duplicate_and_out_of_order_are_explicitly_detected(self) -> None:
        duplicate = ReferenceJudge(self.case_by_id["duplicate_callback_commit_same_mask"]).evaluate()
        reordered = ReferenceJudge(self.case_by_id["out_of_order_charge_same_mask"]).evaluate()
        self.assertEqual(duplicate["verdict"], "DuplicateCommit")
        self.assertEqual(duplicate["checks"]["at_most_once_callback"], "violated")
        self.assertEqual(reordered["verdict"], "OutOfOrder")
        self.assertEqual(reordered["checks"]["save_before_charge"], "violated")
        self.assertEqual(
            self.case_by_id["baseline_save_before_charge"]["effect_mask"],
            self.case_by_id["duplicate_callback_commit_same_mask"]["effect_mask"],
        )
        self.assertEqual(
            self.case_by_id["baseline_save_before_charge"]["effect_mask"],
            self.case_by_id["out_of_order_charge_same_mask"]["effect_mask"],
        )

    def test_missing_causal_edges_never_fake_pass(self) -> None:
        missing = ReferenceJudge(self.case_by_id["missing_causal_edge"]).evaluate()
        unknown = ReferenceJudge(self.case_by_id["charge_commit_unknown"]).evaluate()
        self.assertEqual(missing["verdict"], "Indeterminate")
        self.assertEqual(missing["retryability"], "Unknown")
        self.assertEqual(unknown["verdict"], "Unknown")
        self.assertEqual(unknown["retryability"], "Unknown")
        self.assertNotIn(missing["verdict"], ("Pass", "CancellationException"))
        self.assertNotIn(unknown["verdict"], ("Pass", "CancellationException"))

    def test_operation_counts_ignore_retry_and_annotation_names(self) -> None:
        baseline = ReferenceJudge(self.case_by_id["baseline_save_before_charge"]).evaluate()
        self.assertEqual(baseline["counts"], {"attempt": 1, "ack": 3, "commit": 3, "cleanup": 1})
        mutated = dict(self.case_by_id["baseline_save_before_charge"])
        mutated["retry_annotation"] = "@retry(max_attempts: 0)"
        mutated["expected"] = baseline
        self.assertEqual(ReferenceJudge(mutated).evaluate()["counts"], baseline["counts"])

        # A trace with no explicit callback ack cannot borrow one from the
        # annotation or effect mask.
        no_ack = {
            "id": "no_explicit_ack",
            "trace": [
                {"id": "attempt-1", "op": "attempt", "seq": 1, "operation": "charge", "outcome": "Started", "cause": None},
                {"id": "commit-save-1", "op": "commit", "seq": 2, "operation": "save", "cause": "attempt-1"},
                {"id": "commit-charge-1", "op": "commit", "seq": 3, "operation": "charge", "cause": "commit-save-1", "commit_state": {"enum": "ChargeCommitState", "value": "CommittedBeforeTimeout"}},
            ],
        }
        row = ReferenceJudge(no_ack).evaluate()
        self.assertEqual(row["counts"]["ack"], 0)
        self.assertEqual(row["verdict"], "Indeterminate")

    def test_handoff_is_downstream_readable(self) -> None:
        text = HANDOFF_PATH.read_text(encoding="utf-8")
        self.assertIn("KOV-2029", text)
        self.assertIn("ChargeCommitState", text)
        self.assertIn("CallbackCommitState", text)
        self.assertIn("never `Pass`", text)
        self.assertIn("Do not derive retryability from `effect_mask`", text)

    def test_no_shared_failure_or_effectmask_state_in_fixtures(self) -> None:
        combined = JUDGE_PATH.read_text(encoding="utf-8") + FIXTURE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("enum Failure", combined)
        self.assertNotIn("EffectMask {", combined)
        self.assertNotIn("EffectMask(", combined)
        self.assertNotIn("EffectMask =", combined)


if __name__ == "__main__":
    consume_compiler_arg()
    unittest.main()
