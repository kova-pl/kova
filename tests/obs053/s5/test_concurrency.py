"""Process-level OBS-S5 gates. Set KEEL_OBSD and KOVA to built executables."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import select
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "migrated_l3"))
import test_obsd_mtls as wire

UNAVAILABLE = 2
PARTIAL = 1
BUILD = bytes([17]) * 32
AUTH = BUILD + bytes([145]) * 32
MANIFEST = BUILD + b"".join(
    struct.pack("<IHBB", i, i, 7, 6 if i in (17, 18) else 4) for i in range(1, 29)
)


def routed(name, op, request, body=b""):
    leaf = name.encode()
    return wire.Frame(op, wire.INSTANCE_ROUTE, request, payload=bytes([len(leaf)]) + leaf + body)


def gate(label, samples, limit):
    p95 = sorted(samples)[math.ceil(len(samples) * 0.95) - 1]
    print(f"{label} p95 {p95 * 1000:.2f} ms over {len(samples)} replies", flush=True)
    if p95 > limit:
        raise AssertionError(f"{label} p95 {p95} exceeds {limit}")


class Targets:
    """Serve real, permission-checked UDS leaves. Hold selected replies open."""

    def __init__(self, directory, count):
        self.directory = directory
        self.names = [f"w{i:02}.sock" for i in range(count)]
        self.listeners = {}
        self.blocked = set()
        self.held = []
        self.identity = lambda name: b""
        self.calls = []
        self.respond = None
        self.stopping = threading.Event()
        self.changed = threading.Condition()
        for name in self.names:
            self.listeners[wire.unix_listener(str(directory / name))] = name

    def serve(self):
        while not self.stopping.is_set():
            for listener in select.select(list(self.listeners), [], [], 0.01)[0]:
                conn, _ = listener.accept()
                name = self.listeners[listener]
                try:
                    frame = wire.receive_frame(conn)
                    with self.changed:
                        self.calls.append((name, frame.opcode))
                        if (name, frame.opcode) in self.blocked:
                            self.held.append(conn)
                            self.changed.notify_all()
                            conn = None
                            continue
                    payload = MANIFEST + self.identity(name) if frame.opcode == 1 else b""
                    response = wire.Frame(frame.opcode, 0, frame.request_id, payload=payload)
                    if self.respond:
                        response = self.respond(frame, response)
                    conn.sendall(response.encode())
                except (EOFError, BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    if conn is not None:
                        conn.close()

    def wait_for(self, n):
        with self.changed:
            if not self.changed.wait_for(lambda: len(self.held) >= n, 2):
                raise AssertionError((n, self.calls))

    def release(self):
        with self.changed:
            self.blocked.clear()
            for conn in self.held:
                conn.close()
            self.held.clear()

    def __enter__(self):
        self.pool = ThreadPoolExecutor(1)
        self.task = self.pool.submit(self.serve)
        return self

    def __exit__(self, *exc):
        self.stopping.set()
        self.pool.shutdown()
        self.release()
        for listener in self.listeners:
            listener.close()
        self.task.result()


class ConcurrentDaemon(wire.ObsdMtlsTests):
    def exchange(self, frame):
        return wire.tls_exchange(self.port, self.trusted_tls, frame)

    def timed(self, frame):
        start = time.monotonic()
        response = self.exchange(frame)
        self.assertEqual((response.status, response.request_id), (wire.OK, frame.request_id))
        return time.monotonic() - start

    def test_s5_discovery(self):
        with Targets(self.uds, 64) as targets:
            self.port, daemon = self.launch_daemon(self.work / "fanout", max_tokens=65536)
            samples = []
            for i in range(20):
                # Vary the cache temperature. Cover cold discovery at least twice.
                if i == 10:
                    time.sleep(1.05)
                start = time.monotonic()
                reply = self.exchange(wire.catalog_request(i, 65536))
                samples.append(time.monotonic() - start)
                self.assertEqual(reply.status, wire.OK, daemon.details())
                rows = json.loads(reply.payload)["data"]["instances"]
                self.assertEqual([row["instance_id"] for row in rows], targets.names)
            self.assertEqual(len(targets.calls), 128)
            gate("64 targets", samples, 0.200)
            targets.blocked = {(name, 1) for name in targets.names[:3]}
            time.sleep(1.05)
            reply = self.exchange(wire.catalog_request(60, 65536))
            self.assertEqual(reply.status, PARTIAL)
            result = json.loads(reply.payload)
            self.assertEqual((result["expected"], result["participating"]), (64, 61))
            self.assertEqual([miss["instance"] for miss in result["missing"]], targets.names[:3])
            self.assertEqual([miss["reason"] for miss in result["missing"]], ["timeout"] * 3)
            self.assertTrue(result["deadline_exhausted"])
            self.assertEqual(len(result["data"]["instances"]), 64)

    def test_s5_bulk_outage_and_close(self):
        with Targets(self.uds, 5) as targets, ThreadPoolExecutor(40) as pool:
            self.port, daemon = self.launch_daemon(self.work / "outage")
            targets.blocked = {(name, 7) for name in targets.names[:2]} | {(targets.names[2], 4)}
            for i in range(2):
                pool.submit(self.exchange, routed(targets.names[i], 7, i, AUTH + struct.pack("<QII", 1, 0, 16)))
            pool.submit(self.exchange, routed(targets.names[2], 4, 3, AUTH + struct.pack("<QQI", 1, 1, 1)))
            try:
                targets.wait_for(3)
                requests = [routed(targets.names[4], 1, 100 + i) for i in range(32)]
                futures = [pool.submit(self.timed, f) for f in requests]
                close = routed(targets.names[2], 6, 40, AUTH + struct.pack("<Q", 1))
                self.assertEqual(self.exchange(close).status, wire.OK)
                self.assertIn((targets.names[2], 6), targets.calls)
                gate("interactive under blocked bulk", [f.result() for f in futures], 0.250)
                rss = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(daemon.process.pid)]))
                print(f"loaded daemon RSS {rss} KiB", flush=True)
                self.assertLessEqual(rss, 512 * 1024)
            finally:
                targets.release()

    def test_s5_saturation(self):
        for op, count in [(2, 40), (4, 14)]:
            with self.subTest(opcode=op), Targets(self.uds, count + 1) as targets, ThreadPoolExecutor(count + 1) as pool:
                self.port = self.start_daemon(self.work / f"saturation-{op}")
                targets.blocked = {(name, op) for name in targets.names}
                body = AUTH if op == 2 else AUTH + struct.pack("<QQI", 1, 1, 1)
                try:
                    futures = [pool.submit(self.exchange, routed(name, op, i, body))
                               for i, name in enumerate(targets.names)]
                    targets.wait_for(8 if op == 2 else 3)
                    done, _ = wait(futures, timeout=1, return_when=FIRST_COMPLETED)
                    self.assertTrue(done, "no overload reply")
                    extra = next(iter(done)).result()
                    self.assertEqual(extra.status, UNAVAILABLE)
                    self.assertEqual(json.loads(extra.payload)["error"], "overload")
                finally:
                    targets.release()
            for name in targets.names:
                (self.uds / name).unlink()

    def test_s5_partial_records_leave_room_for_fast_handshake(self):
        self.port, _ = self.launch_daemon(self.work / "partial-records")
        with ExitStack() as stack:
            stalled = []
            for _ in range(16):
                peer = stack.enter_context(socket.create_connection((wire.HOST, self.port), timeout=1))
                peer.sendall(b"\x16\x03\x01\x01\x00")
                stalled.append(peer)
            # All 16 record headers precede this fresh TLS connection in the
            # accept queue. The RPC must finish before the one-second expiry.
            self.assertLess(self.timed(wire.catalog_request(1, 8192)), 0.200)
            self.assertFalse(select.select(stalled, [], [], 0)[0])

    def test_s5_complete_client_hellos_leave_room_for_rpc(self):
        self.port = self.start_daemon(self.work / "complete-hellos")
        with ExitStack() as stack:
            stalled = []
            for _ in range(8):
                outgoing = ssl.MemoryBIO()
                client = self.trusted_tls.wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=wire.HOST)
                with self.assertRaises(ssl.SSLWantReadError):
                    client.do_handshake()
                peer = stack.enter_context(socket.create_connection((wire.HOST, self.port), timeout=1))
                peer.sendall(outgoing.read())
                stalled.append(peer)
            # Confirm every server sent a ServerHello, then withhold the
            # client flight. Include a fresh TLS handshake in the RPC time.
            for peer in stalled:
                hello = wire.receive_exact(peer, 6, time.monotonic() + 1)
                self.assertEqual((hello[0], hello[5]), (22, 2))
            self.assertLess(self.timed(wire.catalog_request(1, 8192)), 0.200)

    def test_s5_idle_authenticated_peers_release_handshake_permits(self):
        self.port = self.start_daemon(self.work / "idle-authenticated")
        with ExitStack() as stack:
            for _ in range(8):
                peer = stack.enter_context(socket.create_connection((wire.HOST, self.port), timeout=1))
                stack.enter_context(self.trusted_tls.wrap_socket(peer, server_hostname=wire.HOST))
            self.assertLess(self.timed(wire.catalog_request(1, 8192)), 0.200)

    def test_s5_stalled_handshakes_and_shutdown(self):
        self.port, daemon = self.launch_daemon(self.work / "sessions")
        with ExitStack() as stack:
            stalled = [stack.enter_context(socket.create_connection((wire.HOST, self.port))) for _ in range(8)]
            time.sleep(0.04)
            samples = [self.timed(wire.catalog_request(i, 8192)) for i in range(3)]
            self.assertLess(max(samples), 0.200, samples)
            self.assertFalse(select.select(stalled, [], [], 0)[0])
            for client in stalled:
                client.sendall(b"\x16\x03\x01\x01\x00")
            time.sleep(0.04)
            self.assertLess(self.timed(wire.catalog_request(4, 8192)), 0.200)
            self.assertFalse(select.select(stalled, [], [], 0)[0])
            with ThreadPoolExecutor(56) as pool:
                frames = [wire.catalog_request(i, 8192) for i in range(56)]
                results = list(pool.map(self.exchange, frames))
                self.assertTrue(all(r.status in (wire.OK, UNAVAILABLE) for r in results))
                self.assertGreaterEqual(sum(r.status == wire.OK for r in results), 32)
            for client in stalled:
                client.settimeout(2)
                self.assertEqual(client.recv(1), b"")
            for data in (b"bad", wire.catalog_request(1, 4096).encode()[:-1] + b"X"):
                with wire.tls_client(self.port, self.trusted_tls) as client:
                    client.sendall(data)
                    with self.assertRaises((EOFError, ssl.SSLError, ConnectionError)):
                        wire.receive_frame(client)
            # No accepted TCP descriptors may survive completion.
            lines = subprocess.check_output(["lsof", "-nP", "-a", "-p", str(daemon.process.pid), "-iTCP"])
            self.assertEqual(len(lines.splitlines()), 2, lines)
            self.assertIn(b"LISTEN", lines)
            for _ in range(8):
                stack.enter_context(socket.create_connection((wire.HOST, self.port)))
            time.sleep(0.04)
            daemon.process.terminate()
            self.assertEqual(daemon.process.wait(timeout=3), 0, daemon.details())

    def test_s5_shutdown_in_flight(self):
        with Targets(self.uds, 5) as targets, ExitStack() as stack:
            self.port, daemon = self.launch_daemon(self.work / "drain")
            targets.blocked = {(name, 7) for name in targets.names}
            clients = []
            for i, name in enumerate(targets.names):
                client = stack.enter_context(wire.tls_client(self.port, self.trusted_tls))
                clients.append(client)
                client.sendall(routed(name, 7, i, AUTH + struct.pack("<QII", 1, 0, 16)).encode())
            targets.wait_for(2)
            stalled = stack.enter_context(socket.create_connection((wire.HOST, self.port)))
            time.sleep(0.04)
            daemon.process.terminate()
            time.sleep(0.04)
            targets.release()
            self.assertEqual(daemon.process.wait(timeout=3), 0, daemon.details())
            for client in [*clients, stalled]:
                client.settimeout(1)
                try:
                    # Running requests can finish before shutdown cancels the queue.
                    if client.recv(65536):
                        self.assertEqual(client.recv(1), b"")
                except (ssl.SSLEOFError, ConnectionResetError):
                    pass

    def test_s5_concurrent_duplicate(self):
        target = self.start_target(self.uds, "alpha.sock", 17)
        audit = self.work / "duplicate"
        port = self.start_daemon(audit)
        with ThreadPoolExecutor(2) as pool:
            leases = list(pool.map(lambda _: self.open_probe(port, target, "duplicate"), range(2)))
        self.assertEqual(leases[0], leases[1])
        records = wire.audit_records(audit.read_bytes())
        self.assertEqual([r["status"] for r in records], ["pending", "ok"] * 2)
        self.assertEqual(len({r["idempotency_key"] for r in records}), 1)
        self.close_probe(port, target, leases[0])

    def test_s5_disconnected_caller(self):
        target = self.start_target(self.work, "alpha.sock", 17)
        audit = self.work / "detached"
        opened = threading.Event()
        disconnected = threading.Event()
        leases = []

        @contextmanager
        def hold_result(reply):
            leases.append(struct.unpack("<QQ", reply.payload)[0])
            opened.set()
            self.assertTrue(disconnected.wait(2))
            yield

        with wire.target_relay(self.uds / target.path.name, target) as intercept:
            port = self.start_daemon(audit)
            intercept(hold_result)
            plan = struct.pack("<16sQII", b"detached", 4000000000, 11, 2)
            plan += struct.pack("<B7xQB15x", 2, 1, 13)
            frame = routed(target.path.name, wire.OPEN_LEASE, 41, target.build + target.token + plan)
            with wire.tls_client(port, self.trusted_tls) as client:
                client.sendall(frame.encode())
                self.assertTrue(opened.wait(2))
            disconnected.set()
            # Close takes the same mutation permit and follows the open's terminal audit.
            self.close_probe(port, target, leases[0])
            self.assertEqual([(r["opcode"], r["status"]) for r in wire.audit_records(audit.read_bytes())],
                             [("OpenLease", "pending"), ("OpenLease", "ok"), ("CloseLease", "ok")])

    def test_s5_restart_pending(self):
        target = self.start_target(self.work, "alpha.sock", 17)
        audit = self.work / "restart"
        admitted = []

        @contextmanager
        def disconnect(reply):
            admitted.append(struct.unpack("<QQ", reply.payload)[0])
            daemon.process.kill()
            daemon.process.wait(timeout=3)
            yield True

        with wire.target_relay(self.uds / target.path.name, target) as intercept:
            port, daemon = self.launch_daemon(audit)
            intercept(disconnect)
            lost = self.obs(port, "probe open", "--plan", self.plan, "--ttl", "4000ms",
                            "--idempotency-key", "restart", target=target)
            self.assertNotEqual(lost.returncode, 0)
            pending, = wire.audit_records(audit.read_bytes())
            self.assertEqual(pending["status"], "pending")
            self.assertNotIn(target.token.hex(), str(pending))
            with audit.open("ab") as stream:
                stream.write(b'{"torn":')
            port = self.start_daemon(audit)
            self.open_probe(port, target, "conflict", status="denied")
            self.assertEqual(wire.audit_records(audit.read_bytes()), [pending])
            lease = self.open_probe(port, target, "restart")
            self.assertEqual(admitted, [lease])
            self.assertEqual([r["status"] for r in wire.audit_records(audit.read_bytes())],
                             ["pending", "pending", "ok"])
            self.close_probe(port, target, lease)
            self.close_probe(port, target, self.open_probe(port, target, "next"))

    def test_s5_restart_failed_retry(self):
        target = self.start_target(self.uds, "alpha.sock", 17)
        audit = self.work / "failed-retry"
        port, daemon = self.launch_daemon(audit)
        lease = self.open_probe(port, target, "interrupted")
        daemon.close()
        pending, success = wire.audit_records(audit.read_bytes())
        self.assertEqual(pending["attempt_id"], success["attempt_id"])
        # Reproduce loss of the terminal record and a subsequent failed
        # authenticated retry, with the same client request ID.
        retry = dict(pending, attempt_id=pending["attempt_id"] + 1)
        records = [pending, retry, dict(retry, status="unavailable"),
                   dict(retry, status="bad_request"), success]
        audit.write_text("".join(json.dumps(row) + "\n" for row in records))
        for _ in range(2):
            port, daemon = self.launch_daemon(audit)
            self.open_probe(port, target, "other", status="denied")
            self.assertEqual(wire.audit_records(audit.read_bytes()), records)
            daemon.close()
        port = self.start_daemon(audit)
        self.assertEqual(self.open_probe(port, target, "interrupted"), lease)
        self.close_probe(port, target, lease)
        self.close_probe(port, target, self.open_probe(port, target, "other"))

    def test_s5_startup_audit_contention(self):
        target = self.start_target(self.uds, "alpha.sock", 17)
        audit = self.work / "startup"
        with audit.open("wb") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            with ThreadPoolExecutor(1) as pool:
                starting = pool.submit(self.start_daemon, audit)
                time.sleep(0.15)
                try:
                    self.assertFalse(starting.done(), "published readiness before recovery")
                finally:
                    fcntl.flock(log, fcntl.LOCK_UN)
                port = starting.result(timeout=3)
        self.close_probe(port, target, self.open_probe(port, target, "recovered"))
        self.assertEqual([r["status"] for r in wire.audit_records(audit.read_bytes())],
                         ["pending", "ok", "ok"])

    def test_s5_startup_audit_lock_timeout(self):
        audit = self.work / "busy"
        with audit.open("wb") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            result = wire.run(self.daemon_command(self.uds, audit, 800, 64), self.work, timeout=4)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn(b"listening", result.stdout)
        self.assertIn(b"audit recovery lock timed out", result.stderr)

    def test_s5_audit_outage(self):
        target = self.start_target(self.uds, "alpha.sock", 17)
        audit = self.work / "locked"
        self.port, daemon = self.launch_daemon(audit)
        self.assertEqual(self.exchange(routed("alpha.sock", 1, 1)).status, wire.OK)
        baseline = audit.read_bytes()
        with audit.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            self.assertEqual(self.exchange(routed("alpha.sock", 1, 2)).status, wire.OK)
            self.assertIn(b"audit degraded", daemon.stderr.read_bytes())
            self.open_probe(self.port, target, "locked", status="denied")
            self.assertEqual(target.emit(17), b"inactive")
            self.assertEqual(audit.read_bytes(), baseline)
        lease = self.open_probe(self.port, target, "retry")
        self.close_probe(self.port, target, lease)

    def test_s5_concurrent_refresh(self):
        with Targets(self.uds, 1) as targets, ThreadPoolExecutor(8) as pool:
            self.port = self.start_daemon(self.work / "refresh")
            name = targets.names[0]
            body = AUTH + struct.pack("<QII", 1, 0, 1)
            # Small PollRing requests bypass mutation serialization and
            # refresh the same socket while other callers consume tickets.
            frames = [routed(name, 7 if i % 3 else 1, i, body if i % 3 else b"")
                      for i in range(96)]
            for frame, reply in zip(frames, pool.map(self.exchange, frames)):
                self.assertEqual((reply.status, reply.request_id), (wire.OK, frame.request_id))
            self.assertEqual(targets.calls.count((name, 7)), 64)
            self.assertGreater(targets.calls.count((name, 1)), 1)

    def test_s5_legacy_generation(self):
        target = self.start_target(self.work, "w00.sock", 17)
        self.port = self.start_daemon(self.work / "legacy")
        with Targets(self.uds, 1) as targets:
            leaf = self.uds / target.path.name
            before = leaf.stat()

            def change_metadata(frame, reply):
                if len(targets.calls) == 2:
                    # Same legacy manifest, inode, owner and final mode.
                    leaf.chmod(0o400)
                    leaf.chmod(0o600)
                return reply

            targets.respond = change_metadata
            self.open_probe(self.port, target, "legacy", status="unavailable")
            self.assertEqual(before.st_ino, leaf.stat().st_ino)
            self.assertNotEqual(before.st_ctime_ns, leaf.stat().st_ctime_ns)
            self.assertEqual(targets.calls, [(target.path.name, 1)] * 2)

    def test_s5_generation(self):
        target = self.start_target(self.work, "w00.sock", 17)
        audit = self.work / "generation"
        self.port = self.start_daemon(audit)
        with Targets(self.uds, 1) as targets:
            for i, values in enumerate([[(8, 1), (9, 1)], [(9, 1), (9, 2)]]):
                targets.identity = lambda name: struct.pack("<4sHHQQ", b"KID1", 1, 24, *values.pop(0))
                self.open_probe(self.port, target, f"change-{i}", status="unavailable")
                self.assertFalse(values)
                self.assertNotIn((target.path.name, wire.OPEN_LEASE), targets.calls)
            self.assertEqual([r["status"] for r in wire.audit_records(audit.read_bytes())],
                             ["pending", "unavailable"] * 2)
            targets.identity = lambda name: b""
            self.assertEqual(self.exchange(routed(target.path.name, 1, 3)).payload, MANIFEST)
        (self.uds / target.path.name).rename(self.work / "old.sock")
        new = self.start_target(self.uds, target.path.name, 34)
        self.assertEqual(self.exchange(routed(target.path.name, 1, 4)).payload[:32], new.build)

    def test_s5_failed_compensating_close(self):
        target = self.start_target(self.work, "w00.sock", 17)
        audit = self.work / "quarantine"
        saved = self.work / "pending"
        port = self.start_daemon(audit)
        opens = []

        def respond(frame, reply):
            if frame.opcode == wire.OPEN_LEASE:
                opens.append(frame)
                if len(opens) == 1:
                    audit.rename(saved)
                    audit.mkdir()
                return wire.Frame(frame.opcode, 512 if len(opens) == 1 else 1024,
                                  frame.request_id, payload=struct.pack("<QQ", 42, 2**62))
            if frame.opcode == 6 and len(opens) == 1:
                return wire.Frame(6, 0, frame.request_id, status=UNAVAILABLE)
            return reply

        with Targets(self.uds, 1) as targets:
            targets.respond = respond
            self.open_probe(port, target, "fresh", status="denied")
            self.assertIn((target.path.name, 6), targets.calls)
            audit.rmdir()
            saved.rename(audit)
            self.open_probe(port, target, "other", status="denied")
            self.assertEqual(len(opens), 1)
            self.assertEqual(self.open_probe(port, target, "fresh"), 42)
            self.close_probe(port, target, 42)
            self.assertEqual(self.open_probe(port, target, "other"), 42)
            self.assertEqual(len(opens), 3)

    def test_s5_fresh_rollback(self):
        target = self.start_target(self.work, "alpha.sock", 17)
        audit = self.work / "rollback"
        saved = self.work / "saved"

        @contextmanager
        def fail_terminal(reply):
            self.assertEqual(reply.flags, 512)
            audit.rename(saved)
            audit.mkdir()
            yield

        with wire.target_relay(self.uds / target.path.name, target) as intercept:
            port = self.start_daemon(audit)
            intercept(fail_terminal)
            self.open_probe(port, target, "fresh", status="denied")
            self.assertEqual(target.emit(12), b"inactive")
            self.assertEqual([r["status"] for r in wire.audit_records(saved.read_bytes())], ["pending"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(ConcurrentDaemon(name) for name in loader.getTestCaseNames(ConcurrentDaemon)
                              if name.startswith("test_s5_"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
