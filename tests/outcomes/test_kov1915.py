"""Replay immutable KOV-1915 evidence or exercise the actual loopback transport."""

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from operations import CommitError
from refund_adapter import CommitUnknown, Domain, Err, Ledger, Ok, Refunds

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS / "cli"))
from test_kov1904_same_effect_business_trace import ReferenceJudge

PACK = json.loads((TESTS / "fixtures/kov1915/refunds_v1.json").read_text())
INPUTS = PACK["inputs"]


def outcome(result):
    if isinstance(result, Ok):
        return result.value
    error = result.error
    if isinstance(error, CommitUnknown):
        return dict(remote="CommitUnknown", transaction_id=error.transaction_id,
                    original=error.original, reconciliation=getattr(error.reconciliation, "value", error.reconciliation))
    return error


class Replay(unittest.TestCase):
    def test_native_runtime_environment(self):
        for module, suite in [("Registration", "loopback"), ("Suites", "replay")]:
            with self.subTest(suite=suite):
                source = (TESTS.parent / "cmake" / f"KovaTest{module}.cmake").read_text()
                marker = f"set_tests_properties(kova_kov1915_refund_{suite} PROPERTIES"
                properties = source.split(marker, 1)[1].split(")", 1)[0]
                self.assertIn('ENVIRONMENT "${_keel_native_test_runtime_env};KOVA_BIN=', properties)

    def test_event_streams(self):
        self.assertEqual(PACK["schema"], "kov1915.refunds.v1")
        domain = Domain(os.environ["KOVA_BIN"])
        for case in PACK["cases"]:
            with self.subTest(case=case["id"]):
                events = [INPUTS[name] for name in case["events"]]
                self.assertEqual(events[0], INPUTS["pay"])
                self.assertEqual(len({e["key"] for e in events}), len(events))
                refunded = 0
                for version, (event, row) in enumerate(zip(events, domain.replay(events)), 1):
                    if version > 1:
                        refunded += event["units"]
                    self.assertLessEqual(refunded, events[0]["units"])
                    self.assertEqual(event["version"], version)
                    self.assertEqual(row, [event["kind"], "Paid", str(refunded), str(version)])
                self.assertEqual(refunded, case["terminal"]["refunded"])

    def test_replay_rejects_before_constructor(self):
        domain = Domain("must-never-be-invoked")
        for name, error in [("legacy", "LegacyEvent"), ("variant", "UnknownVariant"),
                            ("future", "UnknownVersion"), ("bad", "InvalidInput")]:
            with self.assertRaisesRegex(ValueError, error):
                domain.replay([INPUTS["pay"], INPUTS[name]])


class Loopback(unittest.TestCase):
    def setUp(self):
        self.domain = Domain(os.environ["KOVA_BIN"])

    def new_client(self):
        service = Ledger(":memory:", self.domain)
        self.addCleanup(service.db.close)
        client = Refunds(service, ":memory:")
        self.addCleanup(client.pending.close)
        self.assertEqual(service.append(INPUTS["pay"]), "Committed")
        return client

    def test_rollback_has_no_commit_trace(self):
        service = self.new_client().service
        service.db.execute("""CREATE TRIGGER abort_payout BEFORE INSERT ON ledger
                              BEGIN SELECT RAISE(ABORT, 'failed payout'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "failed payout"):
            service.append(INPUTS["a"])
        self.assertNotIn("tx-a", service.traces)
        self.assertEqual(service.events(), [INPUTS["pay"]])
        self.assertEqual(service.audit(), 0)

    def pending_client(self):
        client = self.new_client()
        result = client.submit(INPUTS["a"], "lose_reply", "disconnect")
        self.assertIsInstance(result.error, CommitUnknown)
        return client

    def assert_pending(self, client, failure):
        before = list(client.pending.execute("SELECT * FROM pending"))
        self.assertEqual(client.submit(INPUTS["a"]),
                         Err(CommitUnknown("tx-a", "CommitTimeout", failure)))
        self.assertEqual(list(client.pending.execute("SELECT * FROM pending")), before)
        self.assertEqual(client.service.requests.count(["write", "tx-a"]), 1)

    def test_reconciliation_failures_keep_journal(self):
        client = self.pending_client()
        db = client.service.db
        with db:
            db.execute("UPDATE events SET body = '{' WHERE version = 2")
        self.assert_pending(client, "JSONDecodeError")
        db.close()
        self.assert_pending(client, "ProgrammingError")
        with patch.object(client.service, "call", side_effect=ConnectionResetError):
            self.assert_pending(client, "ConnectionResetError")

    def test_failed_journal_cleanup_keeps_pending(self):
        client = self.pending_client()
        client.pending.execute("""CREATE TRIGGER keep_pending BEFORE DELETE ON pending
                                  BEGIN SELECT RAISE(ABORT, 'busy'); END""")
        self.assert_pending(client, "IntegrityError")

    def test_reconciliation_checks_event_columns(self):
        for change in ("key = 'tx-other'", "version = 4"):
            with self.subTest(change=change):
                client = self.pending_client()
                with client.service.db as db:
                    db.execute(f"UPDATE events SET {change} WHERE version = 2")
                with self.assertRaisesRegex(ValueError, "EventIdentityMismatch"):
                    client.service.audit()
                self.assert_pending(client, CommitError.REJECTED)

    def test_inconsistent_ledger_blocks_payout_and_duplicate(self):
        for change, request in [("UPDATE ledger SET delta = -90", "rest"),
                                ("DELETE FROM ledger", "a")]:
            with self.subTest(change=change):
                client = self.new_client()
                service = client.service
                self.assertEqual(client.submit(INPUTS["a"]), Ok("Committed"))
                with service.db as db:
                    db.execute(change + " WHERE version = 2")
                before = list(db.iterdump())
                self.assertEqual(client.submit(INPUTS[request]), Err("LedgerMismatch"))
                self.assertEqual(list(db.iterdump()), before)
                self.assertNotIn("tx-c", service.traces)
                self.assertEqual(len(service.traces["tx-a"]), 2)

    def test_schedules(self):
        for case in PACK["cases"]:
            with self.subTest(case=case["id"]), tempfile.TemporaryDirectory() as tmp:
                self.run_case(case, Path(tmp))

    def run_case(self, case, root):
        service = Ledger(root / "server.db", self.domain)
        journal = root / "client.db"
        client = Refunds(service, journal)
        try:
            self.assertEqual(service.append(INPUTS["pay"]), "Committed")
            # Both contenders read and decide before either one can append.
            prepared = {}
            for name in case.get("prepare", []):
                snapshot = service.events()
                prepared[name] = dict(INPUTS[name], version=len(snapshot) + 1)
                self.assertEqual(self.domain.replay(snapshot + [prepared[name]])[-1][0], "Refunded")
            for step in case["steps"]:
                if step.get("restart"):
                    client.pending.close()
                    client = Refunds(service, journal)
                name = step["input"]
                item = prepared.get(name, INPUTS[name])
                result = client.submit(item, step.get("fault"), step.get("read_fault"))
                self.assertEqual(outcome(result), step["result"], step)
                if isinstance(result, Err):
                    self.assertNotIn(result.error, ("Committed", "Duplicate", "Reconciled"))
                elif result.value not in ("Committed", "Duplicate", "Reconciled"):
                    self.fail(f"rejection reported as success: {result}")
                service.audit()
            self.assertEqual(service.requests, case["requests"])
            self.assertEqual(set(service.traces), {INPUTS[n]["key"] for n in case["events"]})
            for key, trace in service.traces.items():
                judge = ReferenceJudge(dict(id=key, trace=trace))
                self.assertTrue(judge.sequence_valid() and judge.causal_links_valid())
                self.assertEqual(judge.save_before_charge(), "pass")
                self.assertEqual(judge.count("commit"), 2)
        finally:
            client.pending.close()
            service.db.close()

        # Inspect both databases after all local handles have been released.
        with self.assertRaises(sqlite3.ProgrammingError):
            client.pending.execute("SELECT 1")
        reopened = Ledger(root / "server.db", self.domain)
        with closing(reopened.db), closing(sqlite3.connect(journal)) as db:
            self.assertEqual(reopened.events(), [INPUTS[n] for n in case["events"]])
            pending = [r[0] for r in db.execute("SELECT key FROM pending ORDER BY key")]
            self.assertEqual(dict(refunded=reopened.audit(), pending=pending, local="CleanedUp"),
                             case["terminal"])

    def test_equal_total_wrong_items_cannot_confirm(self):
        service = Ledger(":memory:", self.domain)
        client = Refunds(service, ":memory:")
        with closing(service.db), closing(client.pending):
            service.append(INPUTS["pay"])
            result = client.submit(INPUTS["a"], "lose_reply", "disconnect")
            self.assertIsInstance(result.error, CommitUnknown)
            self.assertEqual(client.submit(INPUTS["rest"]), Ok("Committed"))
            service.db.execute("UPDATE ledger SET delta = -100 - delta WHERE version > 1")
            with self.assertRaisesRegex(ValueError, "LedgerMismatch"):
                service.audit()
            retry = client.submit(INPUTS["a"])
            self.assertEqual(outcome(retry), dict(remote="CommitUnknown", transaction_id="tx-a",
                                                 original="CommitTimeout", reconciliation="rejected"))
            self.assertEqual(service.requests[-1], ["read", "tx-a"])


if __name__ == "__main__":
    unittest.main()
