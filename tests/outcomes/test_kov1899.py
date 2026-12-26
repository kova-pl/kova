"""RFC 0051 loopback comparison and RFC 0043 R5 clock baseline (KOV-1969)."""

import json
import socket
import unittest

from operations import CommitError, Err, Ok, ShortWrite, Sink, receipt


def receive(stream):
    with stream.makefile("rb") as reader:
        return reader.read()


class Service:
    """Drive both ends in lockstep. Faults and durable rows are server-only."""

    def __init__(self):
        self.requests = []
        self.rows = []
        self.keys = set()
        self.notifications = []

    def handle(self, peer, fault):
        op, key, data = json.loads(receive(peer))
        self.requests.append(op)
        if fault == "disconnect":
            return
        if fault == "cancel":
            peer.sendall(b"cancelled")
            return
        if fault == "abort":
            peer.sendall(b"aborted")
            return
        if op == "write" and key not in self.keys:
            self.rows.append(data)
            if key:
                self.keys.add(key)
            event = len(self.rows)
            self.notifications.append(event)
            if fault == "duplicate":
                self.notifications.append(event)
        if fault != "lose_reply":
            peer.sendall(b"committed")

    def call(self, op, key, fault, data="row"):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(3)
            with socket.create_connection(listener.getsockname(), timeout=3) as client:
                client.sendall(json.dumps([op, key, data]).encode())
                client.shutdown(socket.SHUT_WR)
                peer, _ = listener.accept()
                with peer:
                    peer.settimeout(3)
                    self.handle(peer, fault)
                return receipt(receive(client))


def attempt(service, op, fault, key=None, cause="TimedOut"):
    result = service.call(op, key, fault)
    if result not in (Err(CommitError.UNCOMMITTED), Err(CommitError.UNKNOWN)):
        return result
    if cause not in ("TimedOut", "Temporary"):
        return result
    if op == "read" or result.error == CommitError.UNCOMMITTED or key:
        return service.call(op, key, None)
    return result


def compensate(service, primary, cleanup):
    if isinstance(primary, Err):
        cleanup.append(service.call("undo", None, "abort"))
    return primary


class Retry(unittest.TestCase):
    def test_transport_class_alone_never_authorizes_replay(self):
        for cause in ("TimedOut", "Temporary"):
            for op, fault, key, calls, rows in [
                ("read", "disconnect", None, 2, []),
                ("write", "abort", None, 2, ["row"]),
                ("write", "disconnect", None, 1, []),
                ("write", "lose_reply", None, 1, ["row"]),
                ("write", "lose_reply", "order-1", 2, ["row"]),
            ]:
                with self.subTest(cause=cause, op=op, fault=fault, key=key):
                    service = Service()
                    result = attempt(service, op, fault, key, cause)
                    self.assertEqual(result, Ok(None) if calls == 2 else Err(CommitError.UNKNOWN))
                    self.assertEqual(service.requests, [op] * calls)
                    self.assertEqual(service.rows, rows)
                    self.assertEqual(service.notifications, [1] if rows else [])

    def test_cancel_and_duplicate_delivery(self):
        service = Service()
        self.assertEqual(attempt(service, "write", "cancel", "k"), Err(CommitError.CANCELLED))
        self.assertEqual(service.requests, ["write"])
        self.assertEqual(service.rows, [])
        self.assertEqual(attempt(service, "write", "duplicate", "k"), Ok(None))
        self.assertEqual(service.notifications, [1, 1])
        consumer = Service()
        for event in service.notifications:
            self.assertEqual(consumer.call("write", event, None), Ok(None))
        self.assertEqual(consumer.requests, ["write", "write"])
        self.assertEqual(consumer.rows, ["row"])
        self.assertEqual(service.rows, ["row"])

    def test_resume_only_the_unaccepted_suffix(self):
        sink, service = Sink(), Service()
        data = b"abcdefghij"
        partial = sink.write_progress(data)
        self.assertEqual(partial.error.unit, "bytes")
        self.assertEqual(partial.error.cause, ShortWrite.TIMED_OUT)
        self.assertEqual(sink.write_all(data[partial.error.accepted:]), Ok(None))
        self.assertEqual(sink.buffer, data)
        self.assertEqual(service.rows, [])
        self.assertEqual(service.call("write", "k", None, sink.buffer.decode()), Ok(None))
        self.assertEqual(service.rows, ["abcdefghij"])

    def test_compensation_failure(self):
        service = Service()
        primary = attempt(service, "write", "lose_reply")
        cleanup = []
        primary = compensate(service, primary, cleanup)
        self.assertEqual(primary, Err(CommitError.UNKNOWN))
        self.assertEqual(cleanup, [Err(CommitError.UNCOMMITTED)])
        self.assertEqual(service.requests, ["write", "undo"])
        self.assertEqual(service.rows, ["row"])


def clock(total_deadline=None, cancel_at=None, backoff=3):
    """Virtual ticks. A stage timeout grants each stage a fresh ten ticks."""
    now = 0
    starts = []
    for stage, cost in [("connect", 6), ("backoff", backoff), ("read", 5)]:
        limit = total_deadline if total_deadline is not None else now + 10
        outcome = "timeout"
        if cancel_at is not None and cancel_at <= limit:
            limit, outcome = cancel_at, "cancelled"
        if now >= limit:
            return outcome, limit, starts
        starts.append((stage, now))
        now += cost
        if now >= limit:
            return outcome, limit, starts
    return "ok", now, starts


class Deadlines(unittest.TestCase):
    def test_expired_deadline_or_cancelled_parent_skips_connect(self):
        self.assertEqual(clock(total_deadline=0), ("timeout", 0, []))
        self.assertEqual(clock(cancel_at=0), ("cancelled", 0, []))

    def test_remaining_ticks_and_start_counters(self):
        first = [("connect", 0), ("backoff", 6)]
        all_stages = first + [("read", 9)]
        self.assertEqual(clock(), ("ok", 14, all_stages))
        self.assertEqual(clock(10), ("timeout", 10, all_stages))
        self.assertEqual(clock(5), ("timeout", 5, first[:1]))
        self.assertEqual(clock(10, backoff=4), ("timeout", 10, first))
        self.assertEqual(clock(10, cancel_at=7), ("cancelled", 7, first))


if __name__ == "__main__":
    unittest.main()
