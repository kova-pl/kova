#!/usr/bin/env python3
"""Exercise cross-process Kova obs cursors through the production mTLS daemon."""

import argparse
from contextlib import ExitStack
import importlib.util
from pathlib import Path
import re
import struct
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("dwu054", ROOT / "tests/dwu/054/run_tests.py")
dwu = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dwu)


class ObsClientCursorTests(unittest.TestCase):
    compiler = None
    obsd = None
    openssl = None

    @classmethod
    def setUpClass(cls):
        directory = dwu.temporary_root("ko-certs-")
        cls.certs = Path(directory.name)
        cls.addClassCleanup(directory.cleanup)
        dwu.certificates(cls.certs, cls.openssl)

    def setUp(self):
        directory = dwu.temporary_root("ko-cursor-")
        self.root = Path(directory.name)
        self.addCleanup(directory.cleanup)
        uds = self.root / "uds"
        uds.mkdir(mode=0o700)
        processes = ExitStack()
        self.addCleanup(processes.close)
        self.instance = processes.enter_context(dwu.Instance(uds).listening())
        port, _ = processes.enter_context(dwu.daemon(self.obsd, self.root, self.certs, uds))
        self.options = dwu.instance_args(self.root, self.certs, port)

    def cli(self, *args, code=0):
        try:
            result = dwu.cli(self.compiler, self.root, *args, *self.options, code=code)
        except AssertionError as error:
            error.add_note(f"keel-obsd stderr: {(self.root / 'daemon.stderr').read_bytes()!r}")
            raise
        return dwu.document(result) if result.stdout else None, result.stderr

    def open(self, ttl="30s", code=0):
        return self.cli(*dwu.open_args(self.root, ttl=ttl), code=code)

    def close(self, code=0):
        return self.cli("probe", "close", "--lease", str(dwu.LEASE), code=code)

    def page(self, cursor=None, *, lease=dwu.LEASE, tag=dwu.TAG, budget=20_000, code=0):
        args = ("causal-slice", "--lease", str(lease), "--request-tag", str(tag),
                "--max-tokens", str(budget))
        if cursor is not None:
            args += ("--cursor", cursor)
        page, _ = self.cli(*args, code=code)
        if page is not None:
            self.assertLessEqual(page["budget"]["tokens_used"], budget)
        return page

    def checkpoint(self, suffix):
        paths = list(self.root.glob(f"client.jsonl.obs-*.{suffix}"))
        self.assertEqual(len(paths), 1, paths)
        return paths[0]

    def lease_checkpoint(self):
        return self.checkpoint(f"lease-{dwu.LEASE}")

    def test_page_rotation_and_frozen_evidence(self):
        opened, _ = self.open()
        self.assertEqual(opened["data"]["lease_id"], dwu.LEASE)
        first = self.page()
        first_cursor = first["cursor"]
        self.assertTrue(first_cursor)
        self.assertEqual(len(first["data"]["correlated"]), 32)
        self.assertEqual(first["coverage"]["dropped"], 3)

        for invalid in ("../escape", "g" * 32, "0" * 32):
            self.assertEqual(self.page(invalid, code=1)["status"], "denied")
        self.assertEqual(self.page(first_cursor, tag=82, code=1)["status"], "denied")
        self.assertEqual(self.page(first_cursor, lease=38, code=1)["status"], "denied")
        path = self.checkpoint(f"cursor-{first_cursor}")
        saved = path.read_bytes()
        self.assertIsNone(self.page(first_cursor, budget=1, code=1))
        self.assertEqual(path.read_bytes(), saved)
        path.write_bytes(saved + b"tampered\n")
        self.assertEqual(self.page(first_cursor, code=1)["status"], "denied")
        path.write_bytes(saved)

        self.instance.slice_payload = dwu.evidence(events=[dwu.event(71)])
        second = self.page(first_cursor)
        self.assertTrue(second["cursor"])
        self.assertNotEqual(second["cursor"], first_cursor)
        self.assertEqual(self.page(first_cursor, code=1)["status"], "denied")
        final = self.page(second["cursor"])
        self.assertIsNone(final["cursor"])
        self.assertEqual(self.page(second["cursor"], code=1)["status"], "denied")
        rows = [row["entity_id"] for page in (first, second, final) for row in page["data"]["correlated"]]
        self.assertEqual(rows, list(range(1000, 1070)))
        self.assertLessEqual(sum(page["budget"]["tokens_used"] for page in (first, second, final)), 20_000)
        self.assertEqual(self.instance.operations.count(dwu.SLICE), 1)
        self.assertEqual(list(self.root.glob("client.jsonl.obs-*.cursor-*")), [])

    def test_small_continuation_cap_preserves_remaining_budget(self):
        self.open()
        first = self.page(budget=10_000)
        self.assertTrue(first["cursor"])
        cursor = first["cursor"]
        rows = list(first["data"]["correlated"])
        budget_used = first["budget"]["tokens_used"]

        second = self.page(cursor, budget=800)
        self.assertTrue(second["cursor"])
        self.assertGreater(len(second["data"]["correlated"]), 0)
        self.assertLess(len(second["data"]["correlated"]), 32)
        rows.extend(second["data"]["correlated"])
        budget_used += second["budget"]["tokens_used"]

        cursor = second["cursor"]
        while cursor is not None:
            page = self.page(cursor, budget=20_000)
            cursor = page["cursor"]
            rows.extend(page["data"]["correlated"])
            budget_used += page["budget"]["tokens_used"]
            self.assertLessEqual(len(rows), 70)
        self.assertLessEqual(budget_used, 10_000)
        self.assertEqual([row["entity_id"] for row in rows], list(range(1000, 1000 + len(rows))))
        self.assertEqual(self.instance.operations.count(dwu.SLICE), 1)

    def test_expiry_survives_process_exit(self):
        opened, _ = self.open(ttl="2s")
        self.assertLessEqual(opened["guardrails"]["ttl_remaining_ms"], 2_000)
        first = self.page()
        self.assertTrue(first["cursor"])
        remaining = self.instance.deadline - dwu.instance_clock_ns()
        time.sleep(max(0, remaining / 1_000_000_000) + 0.05)
        self.assertEqual(self.page(first["cursor"], code=1)["status"], "expired")
        self.assertEqual(self.instance.operations.count(dwu.SLICE), 1)

    def test_successful_close_removes_lease_checkpoint(self):
        self.open()
        first = self.page()
        lease = self.lease_checkpoint()
        saved = lease.read_bytes()
        self.instance.close_check = lambda: self.assertEqual(lease.read_bytes(), saved)
        self.assertEqual(self.close()[0]["status"], "ok")
        self.assertFalse(lease.exists())
        self.assertEqual(self.page(first["cursor"], code=1)["status"], "denied")

    def test_failed_remote_close_preserves_checkpoint_and_cursor(self):
        self.open()
        first = self.page()
        lease = self.lease_checkpoint()
        saved = lease.read_bytes()
        self.instance.close_check = lambda: self.assertEqual(lease.read_bytes(), saved)
        self.instance.close_status = dwu.DENIED
        self.assertEqual(self.close(code=1)[0]["status"], "denied")
        self.assertEqual(lease.read_bytes(), saved)
        self.assertTrue(self.page(first["cursor"])["cursor"])

        self.instance.close_status = dwu.OK
        self.assertEqual(self.close()[0]["status"], "ok")
        self.assertFalse(lease.exists())

    def test_failed_local_removal_reports_already_closed_lease(self):
        self.open()
        lease = self.lease_checkpoint()
        # Occupy the path with a nonempty directory so cleanup fails even when
        # the suite is run as root, with a writable audit file beside it.
        lease.unlink()
        lease.mkdir()
        marker = lease / "blocked"
        marker.touch()
        self.instance.close_check = lambda: self.assertTrue(marker.is_file())
        response, error = self.close(code=1)
        self.assertEqual(response["status"], "denied")
        self.assertIn(f"remote observability lease {dwu.LEASE} closed", error)
        self.assertIn("checkpoint could not be removed", error)
        self.assertEqual(self.instance.operations.count(dwu.CLOSE), 1)
        self.assertEqual(self.instance.deadline, 0)
        self.assertTrue(marker.is_file())

    def test_missing_local_checkpoint_allows_remote_close(self):
        self.open()
        self.lease_checkpoint().unlink()
        self.assertEqual(self.close()[0]["status"], "ok")
        self.assertEqual(self.instance.operations.count(dwu.CLOSE), 1)
        self.assertEqual(self.instance.deadline, 0)

    def test_open_checkpoint_failure_rolls_back_and_reports_a_leaked_lease(self):
        self.open()
        lease = self.lease_checkpoint()
        self.close()
        lease.mkdir()
        marker = lease / "blocked"
        marker.touch()

        response, error = self.open(code=1)
        self.assertEqual(response["status"], "denied")
        # Scheduling delays can add the runtime's independent stall diagnostic.
        error = re.sub(r"^keel: carrier stalled for \d+ ns; consider TaskMgr\.offload_cpu\n",
                       "", error, flags=re.MULTILINE)
        self.assertEqual(error, "")
        self.assertEqual(self.instance.operations.count(dwu.CLOSE), 2)
        self.assertEqual(self.instance.deadline, 0)

        self.instance.close_status = dwu.DENIED
        response, error = self.open(code=1)
        self.assertEqual(response["status"], "denied")
        self.assertIn(f"remote observability lease {dwu.LEASE}", error)
        self.assertIn("checkpoint write failed", error)
        self.assertIn("rollback failed", error)
        self.assertEqual(self.instance.operations.count(dwu.CLOSE), 3)
        self.assertGreater(self.instance.deadline, dwu.instance_clock_ns())
        self.assertTrue(marker.is_file())

    def test_audit_failure_prevents_remote_admission(self):
        (self.root / "client.jsonl").mkdir()
        response, _ = self.open(code=1)
        self.assertEqual(response["status"], "denied")
        self.assertIn("audit_log", response["coverage"]["missing"])
        self.assertNotIn(dwu.OPEN, self.instance.operations)

    def test_invalid_lease_plan_is_rejected_before_audit_and_admission(self):
        plan = self.root / "invalid-plan.json"
        plan.write_text('{"site_id":11,"instructions":[{"op":13,"op":2}]}', encoding="ascii")
        response, error = self.cli("probe", "open", "--plan", plan, "--idempotency-key", "invalid", code=2)
        self.assertIsNone(response)
        self.assertIn("duplicate instruction field", error)
        self.assertFalse((self.root / "client.jsonl").exists())
        self.assertNotIn(dwu.OPEN, self.instance.operations)

    def test_malformed_evidence_and_entity_generation_are_rejected(self):
        self.open()
        self.instance.slice_payload = self.instance.slice_payload[:-1]
        self.assertEqual(self.page(code=1)["status"], "unavailable")
        detail, _ = self.cli("drill-down", "--lease", str(dwu.LEASE), "--entity", "555:8", code=1)
        self.assertEqual(detail["status"], "unavailable")
        self.assertIn("entity_generation", detail["coverage"]["missing"])

    def test_overview_preserves_stale_shard(self):
        stale = struct.pack("<IIQII", 1, 2, 88, 1234, 3)
        self.instance.overview_payload = dwu.evidence(entities=[dwu.entity()], shards=[stale])
        overview, _ = self.cli("overview")
        shard = overview["coverage"]["shard_epochs"][0]
        self.assertEqual(shard["status"], "stale")
        self.assertEqual(shard["running_since"], 88)
        self.assertEqual(shard["last_site"], 1234)

    def test_partial_ring_capture_survives_a_malformed_next_page(self):
        self.open()
        self.instance.slice_status = dwu.UNAVAILABLE
        self.instance.slice_payload = b""
        self.instance.overview_payload = struct.pack("<QQII", 0, 0, 0, 1)
        self.instance.poll_replies = [
            (dwu.PARTIAL, struct.pack("<II", 2, 3) + dwu.event(0) + dwu.event(1)),
            (dwu.OK, struct.pack("<II", 1, 3)),
        ]
        page = self.page()
        self.assertEqual(page["status"], "partial")
        self.assertEqual(page["coverage"]["dropped"], 3)
        self.assertIn("event_history", page["coverage"]["missing"])
        self.assertTrue(page["data"]["history_gap"])
        self.assertEqual([row["entity_id"] for row in page["data"]["correlated"]], [1000, 1001])
        self.assertEqual(self.instance.operations.count(dwu.POLL), 3)

    def test_windowed_ring_sequences_budget_and_terminal_drops(self):
        cases = [
            ([(0, 2, 0, 0, [0]), (1, 2, 0, 1, [1])], False, 0, False, [0, 1]),
            ([(2, 4, 0, 1, [2, 3])], True, 0, False, [2, 3]),
            ([(0, 2, 4, 1, [0, 1])], True, 4, False, [0, 1]),
            ([(0, 3, 0, 2, [0, 1])], False, 0, True, [0, 1]),
            ([(0, 3, 0, 0, [0, 1]), (2, 5, 2, 2, [2])], True, 2, True, [0, 1, 2]),
            ([(0, 3, 0, 0, [0, 1]), (2, 2, 0, 1, [])], False, 0, True, [0, 1]),
            ([(0, 3, 2, 0, [0, 1]), (2, 3, 1, 1, [2])], True, 2, True, [0, 1]),
            ([(0, 1, 0, 2, [])], False, 0, True, []),
        ]
        for pages, gap, drops, incomplete, rows in cases:
            with self.subTest(pages=pages):
                self.open()
                self.instance.windowed_poll = True
                self.instance.slice_status = dwu.UNAVAILABLE
                self.instance.slice_payload = b""
                self.instance.overview_payload = struct.pack("<QQII", 0, 0, 0, 1)
                self.instance.poll_replies = [
                    (dwu.OK, struct.pack("<QQIII", oldest, head, dropped, state, len(events))
                     + b"".join(dwu.event(i) for i in events))
                    for oldest, head, dropped, state, events in pages
                ]
                page = self.page()
                self.assertEqual(page["status"], "partial")
                self.assertEqual(page["data"]["history_gap"], gap)
                self.assertEqual(page["coverage"]["dropped"], drops)
                missing = page["coverage"]["missing"]
                self.assertIn("scheduler_snapshot", missing)
                self.assertEqual("ring_history" in missing, gap)
                self.assertEqual("event_history" in missing, incomplete)
                self.assertEqual([row["entity_id"] for row in page["data"]["correlated"]],
                                 [1000 + i for i in rows])
                self.assertFalse(self.instance.poll_replies)
                self.close()

    def test_causal_edges_keep_only_proved_pairs(self):
        def correlated(row, kind, peer, peer_generation=1, tag=dwu.TAG):
            return dwu.EVENT.pack(100 + row, 1000 + row, tag, 1, 4, 0, kind, 0,
                                  peer, peer_generation, 0)

        self.open()
        self.instance.slice_payload = dwu.evidence(events=[
            correlated(0, 256, 12),
            correlated(1, 257, 12),
            correlated(2, 262, 14),
            correlated(3, 263, 14),
            correlated(4, 256, 0, 0),
            correlated(5, 263, 16, tag=82),
        ])
        page = self.page()
        self.assertEqual([edge["kind"] for edge in page["data"]["causal_edges"]],
                         ["task_handoff", "task_scope", "io_token_match"])
        self.assertEqual([row["entity_id"] for row in page["data"]["correlated"]], [1004, 1005])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", required=True, type=dwu.executable)
    parser.add_argument("--obsd", required=True, type=dwu.executable)
    parser.add_argument("--openssl", default=dwu.default_openssl(), type=dwu.executable)
    args, tests = parser.parse_known_args()
    ObsClientCursorTests.compiler = args.keelc
    ObsClientCursorTests.obsd = args.obsd
    ObsClientCursorTests.openssl = args.openssl
    unittest.main(argv=[sys.argv[0], *tests])


if __name__ == "__main__":
    main()
