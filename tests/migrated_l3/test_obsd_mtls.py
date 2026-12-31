#!/usr/bin/env python3
"""Exercise keel-obsd and kova obs as separate processes over loopback TLS.

Run with python3 tests/migrated_l3/test_obsd_mtls.py [keel-obsd].
By default kova and libkova_rt_obs_stub.a come from the daemon's build directory.

The daemon CLI does not expose the listener's rejected counter. The tests
check TLS alerts when available, server-side verification failures, and audit exclusion.
The kova CLI requires a client certificate and key for HTTPS. Its empty
exit-1 response cannot distinguish unavailable from denied.

The pinned-directory test uses an audit file lock and lsof to synchronize
the swap with the pending append.
"""

import argparse
import errno
import fcntl
import json
import os
import re
import select
import shlex
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
STARTUP_TIMEOUT = 10
IO_TIMEOUT = 5
COMMAND_TIMEOUT = 10

# KeelObsWire v1 and its mTLS extensions from rt_obs_stub.h and mtls_transport.hpp.
HEADER = struct.Struct("<IHHIIQII")
MAGIC, VERSION, MAX_PAYLOAD = 0x53424F4B, 1, 65536
OVERVIEW, OPEN_LEASE, CLOSE_LEASE, POLL_RING = 2, 3, 6, 7
OK, DENIED, BAD_REQUEST = 0, 3, 5
INSTANCE_ROUTE, CLUSTER_OVERVIEW, LEASE_REPLAYED = 1, 2, 0x400
PAGE_HEADER = struct.Struct("<II")
EVENT = struct.Struct("<QQQIIIHHqqq")
ALPHA_POLL, BETA_POLL, ALPHA_CLOSE, BETA_CLOSE = 900, 901, 902, 903

# The fixture provides the original deterministic snapshot and emit controls.
# Admission, authentication, ring storage, and UDS serving use the built stub.
TARGET_SOURCE = r"""
#include "kova/runtime/rt_coro.h"

#include <inttypes.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static keel_obs_status_t snapshot(void *ctx, uint16_t opcode, uint64_t identity,
                                  uint32_t generation, const uint8_t *build,
                                  uint8_t *out, uint32_t *length) {
    (void)ctx;
    const bool entity = opcode == KEEL_OBS_OP_DRILL_DOWN || opcode == KEEL_OBS_OP_OVERVIEW;
    const bool event = opcode == KEEL_OBS_OP_CAUSAL_SLICE;
    const keel_obs_evidence_header_t evidence = {
        .shards = 1, .entities = entity, .events = event,
        .build_id_bytes = 2 * KEEL_OBS_BUILD_ID_BYTES,
    };
    const keel_obs_shard_wire_t shard = {.epoch = 1};
    const char digits[] = "0123456789abcdef";
    uint8_t *next = out;
    memcpy(next, &evidence, sizeof(evidence));
    next += sizeof(evidence);
    for (size_t i = 0; i < KEEL_OBS_BUILD_ID_BYTES; ++i) {
        *next++ = (uint8_t)digits[build[i] >> 4];
        *next++ = (uint8_t)digits[build[i] & 15];
    }
    memcpy(next, &shard, sizeof(shard));
    next += sizeof(shard);
    if (entity) {
        const keel_obs_entity_snap_t record = {
            .entity_id = identity ? identity : 17,
            .generation = generation ? generation : 1,
            .wait_kind = KEEL_OBS_WAIT_PARKED,
        };
        memcpy(next, &record, KEEL_OBS_ENTITY_WIRE_BYTES);
        next += KEEL_OBS_ENTITY_WIRE_BYTES;
    }
    if (event) {
        const keel_obs_event_rec_t record = {
            .entity_id = 17, .request_tag = identity, .generation = 1,
            .event_kind = 0x100, /* keel::obs::EventKind::handoff */
            .fields = {18, 1, 0},
        };
        memcpy(next, &record, sizeof(record));
        next += sizeof(record);
    }
    *length = (uint32_t)(next - out);
    return KEEL_OBS_OK;
}

int main(int argc, char **argv) {
    if (argc != 4) return 2;
    const unsigned id = (unsigned)strtoul(argv[2], NULL, 16);
    keel_obs_config_t config = {
        .worker_count = 1, .ring_capacity = 8, .attempts_per_worker = 32,
        .page_units_per_worker = 128, .probe_units = 8, .soft_pressure = 2,
        .hard_pressure = 4, .max_ttl_ns = 5000000000ULL, .budget_window_ns = 1,
        .cooldown_ns = 10000000, .probe_window_ns = 1000000,
        .snapshot = argv[3][0] == '1' ? snapshot : NULL,
    };
    memset(config.auth.build_id, (int)id, sizeof(config.auth.build_id));
    memset(config.auth.token, (int)(128 + id), sizeof(config.auth.token));
    keel_obs_stub_t *stub = keel_obs_init(&config);
    if (!stub) {
        fputs("keel_obs_init failed\n", stderr);
        return 1;
    }
    const int listener = keel_obs_listen(stub, argv[1]);
    if (listener < 0) {
        perror("keel_obs_listen");
        keel_obs_destroy(stub);
        return 1;
    }
    setvbuf(stdout, NULL, _IOLBF, 0);
    puts("ready");
    struct pollfd fds[] = {{STDIN_FILENO, POLLIN, 0}, {listener, POLLIN, 0}};
    int ready;
    while ((ready = poll(fds, 2, -1)) > 0) {
        if (fds[0].revents & (POLLIN | POLLHUP)) {
            uint64_t entity;
            if (scanf("%" SCNu64, &entity) != 1) break;
            const keel_obs_event_rec_t event = {
                .entity_id = entity, .request_tag = 42,
                .generation = 1, .site_id = KEEL_OBS_TASK_PARK,
            };
            const keel_obs_emit_result_t emitted = keel_obs_emit(stub, 0, event);
            if (emitted == KEEL_OBS_EMIT_RECORDED) puts("recorded");
            else if (emitted == KEEL_OBS_EMIT_INACTIVE) puts("inactive");
            else printf("unexpected emit result %d\n", (int)emitted);
        }
        if (fds[1].revents & POLLIN) keel_obs_serve_once(stub);
    }
    if (ready < 0) perror("poll");
    keel_obs_destroy(stub);
    return ready < 0;
}
"""

# Limit only the daemon's file writes. Ignoring SIGXFSZ makes a write that
# crosses the limit return a short count and lets the daemon roll it back.
LIMIT_FILE_SIZE = """
import os, resource, signal, sys
limit = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
os.execv(sys.argv[2], sys.argv[2:])
"""


def run(command, cwd, timeout=COMMAND_TIMEOUT):
    return subprocess.run(command, cwd=cwd, capture_output=True, timeout=timeout, check=False)


def observation_link_arguments(stub, platform=None):
    """Return archive arguments that resolve the observation runtime cycle."""
    stub = Path(stub)
    core = stub.with_name("libkova_rt_core.a")
    if not core.is_file():
        return [stub.resolve()]

    archives = [stub.resolve(), core.resolve()]
    platform = sys.platform if platform is None else platform
    if platform.startswith("linux"):
        runtime = stub.with_name("libkova_rt.a")
        if stub.name != runtime.name and runtime.is_file():
            archives.append(runtime.resolve())
        return ["-Wl,--start-group", *archives, "-Wl,--end-group"]
    return archives


def transcript(result):
    return (
        f"{result.args!r} exited {result.returncode}\n"
        f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
        + getattr(result, "daemon_details", "")
    )


def require_command(command):
    path = shutil.which(command)
    if path is None:
        raise RuntimeError(f"required executable missing or non-executable: {command}")
    return Path(path).absolute()


def openssl_command():
    if configured := os.environ.get("OPENSSL"):
        return require_command(configured)
    if sys.platform == "darwin":
        for prefix in ("/opt/homebrew", "/usr/local"):
            if found := shutil.which(f"{prefix}/opt/openssl@3/bin/openssl"):
                return Path(found)
    return require_command("openssl")


class Certificates:
    def __init__(self, directory, openssl):
        self.directory = directory
        self.openssl = openssl
        for ca in ("trusted-ca", "untrusted-ca"):
            self.generate(
                "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", f"/CN={ca}", "-keyout", f"{ca}.key", "-out", f"{ca}.pem",
                "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            )
        (directory / "index.txt").touch()
        (directory / "serial").write_text("01\n", encoding="ascii")
        (directory / "ca.cnf").write_text(
            "[ca]\ndefault_ca=issuer\n[issuer]\nunique_subject=no\n"
            "database=index.txt\nserial=serial\nnew_certs_dir=.\n"
            "default_md=sha256\ndefault_days=1\npolicy=policy\n"
            "[policy]\ncommonName=supplied\n"
            "[server_cert]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
            "subjectAltName=IP:127.0.0.1\n"
            "[client_cert]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=clientAuth\n",
            encoding="ascii",
        )
        self.issue("server", "keel-obsd", "trusted-ca", "server_cert")
        self.issue("trusted", "keel-agent", "trusted-ca", "client_cert")
        self.issue("untrusted", "keel-agent", "untrusted-ca", "client_cert")
        self.issue(
            "expired", "keel-agent", "trusted-ca", "client_cert",
            "-startdate", "20010101000000Z", "-enddate", "20010102000000Z",
        )

    def generate(self, *args):
        result = run([self.openssl, *args], self.directory, timeout=30)
        if result.returncode != 0:
            raise RuntimeError(transcript(result))

    def issue(self, name, cn, ca, extension, *dates):
        self.generate(
            "req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={cn}",
            "-keyout", f"{name}.key", "-out", f"{name}.csr",
        )
        self.generate(
            "ca", "-batch", "-notext", "-config", "ca.cnf",
            "-cert", f"{ca}.pem", "-keyfile", f"{ca}.key", "-extensions", extension,
            "-in", f"{name}.csr", "-out", f"{name}.pem", *dates,
        )

    def path(self, name):
        return self.directory / name

    def arguments(self, certificate):
        return [
            "--cert", self.path(f"{certificate}.pem"), "--key", self.path(f"{certificate}.key"),
            "--ca", self.path("trusted-ca.pem"),
        ]

    def context(self, certificate):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_verify_locations(self.path("trusted-ca.pem"))
        if certificate:
            context.load_cert_chain(self.path(f"{certificate}.pem"), self.path(f"{certificate}.key"))
        return context


class Child:
    def __init__(self, command, cwd, stderr, *, control=False, env=None):
        self.stderr = stderr
        self.pending = bytearray()
        with stderr.open("wb") as log:
            self.process = subprocess.Popen(
                command, cwd=cwd, env=env, stderr=log, stdout=subprocess.PIPE,
                stdin=subprocess.PIPE if control else subprocess.DEVNULL,
            )

    def line(self, timeout=STARTUP_TIMEOUT):
        deadline = time.monotonic() + timeout
        descriptor = self.process.stdout.fileno()
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
                raise AssertionError(f"timed out waiting for {self.process.args!r}\n{self.details()}")
            chunk = os.read(descriptor, 4096)
            if not chunk:
                raise AssertionError(f"unexpected EOF from {self.process.args!r}\n{self.details()}")
            self.pending.extend(chunk)
        line, _, self.pending = self.pending.partition(b"\n")
        return bytes(line)

    def details(self):
        return f"exit: {self.process.poll()}, stderr: {self.stderr.read_bytes()!r}"

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=3)
        finally:
            self.process.stdout.close()
            if self.process.stdin is not None:
                self.process.stdin.close()


class Target:
    def __init__(self, child, path, identity):
        self.child = child
        self.path = path
        self.build = bytes([identity]) * 32
        self.token = bytes([128 + identity]) * 32

    def emit(self, entity):
        self.child.process.stdin.write(f"{entity}\n".encode("ascii"))
        self.child.process.stdin.flush()
        return self.child.line(IO_TIMEOUT)


@dataclass
class Frame:
    opcode: int
    flags: int
    request_id: int
    status: int = OK
    payload: bytes = b""

    def encode(self):
        header = HEADER.pack(
            MAGIC, VERSION, self.opcode, len(self.payload), self.flags, self.request_id,
            self.status, 0,
        )
        crc = zlib.crc32(self.payload, zlib.crc32(header))
        return header[:-4] + struct.pack("<I", crc) + self.payload


def receive_exact(stream, size, deadline):
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"timed out reading {size} frame bytes")
        stream.settimeout(remaining)
        chunk = stream.recv(size - len(data))
        if not chunk:
            raise EOFError(f"received {len(data)} out of {size} frame bytes")
        data.extend(chunk)
    return bytes(data)


def receive_frame(stream):
    deadline = time.monotonic() + IO_TIMEOUT
    header = receive_exact(stream, HEADER.size, deadline)
    magic, version, opcode, length, flags, request_id, status, crc = HEADER.unpack(header)
    if magic != MAGIC or version != VERSION or length > MAX_PAYLOAD:
        raise AssertionError(f"bad KeelObsWire header: {header.hex()}")
    payload = receive_exact(stream, length, deadline)
    reply = Frame(opcode, flags, request_id, status, payload)
    if crc != struct.unpack_from("<I", reply.encode(), HEADER.size - 4)[0]:
        raise AssertionError(f"CRC mismatch in response {request_id}")
    return reply


@contextmanager
def tls_client(port, context):
    with socket.create_connection((HOST, port), timeout=IO_TIMEOUT) as tcp:
        with context.wrap_socket(tcp, server_hostname=HOST, suppress_ragged_eofs=False) as tls:
            yield tls


def tls_exchange(port, context, request):
    with tls_client(port, context) as tls:
        tls.sendall(request.encode())
        return receive_frame(tls)


def catalog_request(request_id, budget):
    return Frame(OVERVIEW, CLUSTER_OVERVIEW, request_id, payload=struct.pack("<Q", budget))


def unix_listener(path):
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(path)
        os.chmod(path, 0o600)
        server.listen(8)
        return server
    except BaseException:
        server.close()
        raise


@contextmanager
def target_relay(public_path, target):
    # Use the actual target replies and pause one OpenLease at the UDS/TLS
    # boundary so an external audit fault is guaranteed to follow admission.
    stop = threading.Event()
    intercept = []

    def serve(listener):
        while not stop.is_set():
            if not select.select([listener], [], [], 0.05)[0]:
                continue
            connection, _ = listener.accept()
            with connection, socket.socket(socket.AF_UNIX) as backend:
                request = receive_frame(connection)
                backend.settimeout(IO_TIMEOUT)
                backend.connect(os.fspath(target.path))
                backend.sendall(request.encode())
                response = receive_frame(backend)
                hook = nullcontext()
                if request.opcode == OPEN_LEASE and intercept:
                    hook = intercept.pop()(response)
                with hook as disconnected:
                    if disconnected:
                        continue
                    connection.settimeout(IO_TIMEOUT)
                    connection.sendall(response.encode())

    with unix_listener(os.fspath(public_path)) as listener, ThreadPoolExecutor(1) as worker:
        future = worker.submit(serve, listener)
        try:
            yield intercept.append
        finally:
            stop.set()
            future.result(timeout=2 * IO_TIMEOUT)


def audit_records(text):
    if not text or not text.endswith(b"\n"):
        raise AssertionError("expected complete audit JSON lines")
    records = [json.loads(line) for line in text.split(b"\n")[:-1]]
    if any(not isinstance(record, dict) for record in records):
        raise AssertionError("expected audit JSON objects")
    return records


def check_audit_pairing(text):
    pending, admitted, closed, polled = set(), set(), set(), set()
    try:
        for record in audit_records(text):
            request_id, timestamp = record["request_id"], record["timestamp_ns"]
            instance, opcode, status = record["instance_id"], record["opcode"], record["status"]
            if (
                not all(type(value) is int and 0 <= value < 2**64 for value in (request_id, timestamp))
                or record["peer_cn"] != "keel-agent" or not isinstance(instance, str)
                or not all(isinstance(value, str) and value for value in (opcode, status))
            ):
                return False
            key = (instance, request_id)
            if opcode == "OpenLease":
                if status == "pending":
                    pending.add(key)
                else:
                    if status == "ok":
                        if key not in pending:
                            return False
                        admitted.add(instance)
                    pending.discard(key)
            if opcode == "CloseLease" and status == "ok":
                closed.add(key)
            if opcode == "PollRing" and status == "ok":
                polled.add(key)
    except (AssertionError, ValueError, KeyError):
        return False
    return (
        {"alpha.sock", "beta.sock"} <= admitted
        and closed == {("alpha.sock", ALPHA_CLOSE), ("beta.sock", BETA_CLOSE)}
        and {("alpha.sock", ALPHA_POLL), ("beta.sock", BETA_POLL)} <= polled
    )


class ObsdMtlsTests(unittest.TestCase):
    daemon_path = None
    compiler_path = None
    stub_library = None

    @classmethod
    def setUpClass(cls):
        if os.name != "posix" or not ssl.HAS_TLSv1_3:
            raise RuntimeError("POSIX UDS and Python TLS 1.3 support are required")
        default_daemons = [
            ROOT / "build" / preset / "kova-obsd"
            for preset in ("macos-arm64-release", "linux-x64-release",
                           "macos-arm64-debug", "linux-x64-debug", "")
        ]
        default = next((path for path in default_daemons if path.is_file()), default_daemons[0])
        cls.daemon_binary = require_command(cls.daemon_path or os.environ.get("KEEL_OBSD") or default)
        build_dir = cls.daemon_binary.parent
        cls.compiler = require_command(cls.compiler_path or os.environ.get("KOVA") or build_dir / "kova")
        stub = cls.stub_library or build_dir / "libkova_rt_obs_stub.a"
        if not stub.is_file():
            raise RuntimeError(f"required runtime stub library missing: {stub}")

        libraries = observation_link_arguments(stub)

        # A short, trusted parent also fits Darwin's sockaddr_un path limit.
        shared = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="ko-certs-", dir="/tmp")))
        cls.certs = Certificates(shared, openssl_command())
        cc = shlex.split(os.environ.get("CC") or "cc")
        if not cc:
            raise RuntimeError("CC must name a C compiler")
        cc[0] = require_command(cc[0])
        source = shared / "target.c"
        source.write_text(TARGET_SOURCE, encoding="ascii")
        cls.target_binary = shared / "target"
        result = run(
            [*cc, "-std=c11", "-Wall", "-Wextra", "-I", ROOT / "runtime/abi/include",
             source, *libraries, "-o", cls.target_binary],
            shared, timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(transcript(result))

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="ko-", dir="/tmp")))
        self.daemons = {}
        self.uds = self.work / "uds"
        self.uds.mkdir(mode=0o700)
        self.plan = self.work / "plan.json"
        self.plan.write_text(
            json.dumps({"site_id": 11, "instructions": [{"op": 2, "imm": 1}, {"op": 13}]}),
            encoding="ascii",
        )
        self.trusted_tls = self.certs.context("trusted")

    def start_target(self, directory, name, identity, *, snapshots=True):
        path = directory / name
        process = Child(
            [self.target_binary, path, f"{identity:02x}", str(int(snapshots))],
            self.work, self.work / f"target-{identity:02x}.stderr", control=True,
        )
        self.addCleanup(process.close)
        self.assertEqual(process.line(), b"ready", process.details())
        return Target(process, path, identity)

    def daemon_command(self, uds, audit, max_tokens, max_instances):
        return [
            self.daemon_binary, "--listen", f"{HOST}:0", "--uds-dir", uds,
            *self.certs.arguments("server"), "--audit-log", audit,
            "--max-tokens", str(max_tokens), "--max-instances", str(max_instances),
        ]

    def start_daemon(self, audit, **options):
        port, _ = self.launch_daemon(audit, **options)
        return port

    def launch_daemon(self, audit, *, uds=None, max_tokens=800, max_instances=64, file_limit=None):
        command = self.daemon_command(uds or self.uds, audit, max_tokens, max_instances)
        if file_limit is not None:
            command = [sys.executable, "-c", LIMIT_FILE_SIZE, str(file_limit), *command]
        process = Child(command, self.work, self.work / f"{audit.name}.stderr",
                        env={**os.environ, "KEEL_OBS_DEBUG": "1", "KOVA_OBS_DEBUG": "1"})
        if os.environ.get("KEEL_OBS_DEBUG") == "1":
            self.addCleanup(lambda: print(f"keel-obsd {process.details()}", file=sys.stderr))
        self.addCleanup(process.close)
        line = process.line()
        ready = re.fullmatch(rb"(?:kova|keel)-obsd listening on port ([0-9]+)", line)
        self.assertIsNotNone(ready, (line, process.details()))
        port = int(ready[1])
        self.assertIn(port, range(1, 65536))
        self.assertIsNone(process.process.poll(), process.details())
        self.daemons[port] = process
        return port, process

    def obs(self, port, operation, *args, target=None, instance=None, build=None, token=None):
        url = f"https://{HOST}:{port}"
        if target is not None:
            url += "/" + (instance or target.path.name)
            args += (
                "--build-id", (target.build if build is None else build).hex(),
                "--token", (target.token if token is None else token).hex(),
                "--audit", self.work / "client.jsonl",
            )
        result = run(
            [self.compiler, "obs", *operation.split(), "--target", url, "--json",
             *self.certs.arguments("trusted"), *args],
            self.work,
        )
        result.daemon_details = f"\nkeel-obsd {self.daemons[port].details()}"
        if os.environ.get("KEEL_OBS_DEBUG") == "1" and result.stderr:
            print(transcript(result), file=sys.stderr)
        return result

    def json_response(self, result, status, *, budget=None, reason=None):
        self.assertEqual(result.returncode, 0 if status in ("ok", "partial") else 1, transcript(result))
        self.assertTrue(result.stdout.endswith(b"\n"), transcript(result))
        body = json.loads(result.stdout)
        self.assertEqual(body["status"], status, transcript(result))
        if budget is not None:
            size = len(result.stdout) - 1
            self.assertEqual(body["budget"]["tokens_used"], size)
            self.assertEqual(body["budget"]["bytes_used"], size)
            self.assertLessEqual(size, budget)
        if reason is not None:
            self.assertIn(reason, body["coverage"]["missing"])
        return body

    def empty_denial(self, result):
        # Keep scheduler warnings in the transcript. This assertion checks the CLI's output.
        stderr = re.sub(rb"(?m)^keel: carrier stalled for [0-9]+ ns; consider TaskMgr\.offload_cpu\n",
                        b"", result.stderr)
        self.assertEqual((result.returncode, result.stdout, stderr), (1, b"", b""), transcript(result))

    def open_probe(self, port, target, key, *, ttl=4000, status="ok"):
        response = self.json_response(
            self.obs(
                port, "probe open", "--plan", self.plan, "--ttl", f"{ttl}ms",
                "--idempotency-key", key, target=target,
            ),
            status, reason="lease" if status != "ok" else None,
        )
        return response["data"].get("lease_id")

    def close_probe(self, port, target, lease):
        self.json_response(self.obs(port, "probe close", "--lease", str(lease), target=target), "ok")

    def route(self, port, name, opcode, request_id, payload, status=OK):
        name = os.fsencode(name)
        request = Frame(opcode, INSTANCE_ROUTE, request_id, payload=bytes([len(name)]) + name + payload)
        reply = tls_exchange(port, self.trusted_tls, request)
        self.assertEqual((reply.opcode, reply.flags, reply.request_id, reply.status),
                         (opcode, 0, request_id, status))
        return reply.payload

    def poll_ring(self, port, target, lease, request_id, entity):
        args = target.build + target.token + struct.pack("<QII", lease, 0, 16)
        page = self.route(port, target.path.name, POLL_RING, request_id, args)
        self.assertEqual(len(page), PAGE_HEADER.size + EVENT.size)
        self.assertEqual(PAGE_HEADER.unpack_from(page), (1, 0))
        self.assertEqual(EVENT.unpack_from(page, PAGE_HEADER.size)[1], entity)

    def close_ring(self, port, target, lease, request_id):
        args = target.build + target.token + struct.pack("<Q", lease)
        self.assertEqual(self.route(port, target.path.name, CLOSE_LEASE, request_id, args), b"")

    def test_cluster_routing_authentication_and_leases(self):
        alpha = self.start_target(self.uds, "alpha.sock", 0x11)
        beta = self.start_target(self.uds, "beta.sock", 0x22, snapshots=False)
        (self.uds / "alias.sock").symlink_to(alpha.path)
        (self.uds / "regular.sock").touch()
        audit = self.work / "cluster.jsonl"
        port = self.start_daemon(audit)

        full = self.json_response(self.obs(port, "overview", "--max-tokens", "8192"), "ok", budget=800)
        instances = full["data"]["instances"]
        self.assertEqual([row["instance_id"] for row in instances], ["alpha.sock", "beta.sock"])
        self.assertEqual([row["build_id"] for row in instances], ["1" * 64, "2" * 64])
        self.assertTrue(all(row["coverage"]["manifest"] is True for row in instances))
        size = full["budget"]["tokens_used"]
        short_result = self.obs(port, "overview", "--max-tokens", str(size - 1))
        short = self.json_response(short_result, "partial", budget=size - 1, reason="token_budget")
        self.assertLess(short["budget"]["tokens_used"], size)
        self.empty_denial(self.obs(port, "overview", "--max-tokens", "1"))
        tiny = tls_exchange(port, self.trusted_tls, catalog_request(899, 1))
        self.assertEqual(tiny, Frame(OVERVIEW, 0, 899, DENIED))
        capped = self.start_daemon(self.work / "capped.jsonl", max_tokens=size - 1)
        capped_result = self.obs(capped, "overview", "--max-tokens", "8192")
        self.json_response(capped_result, "partial", budget=size - 1, reason="token_budget")
        self.assertEqual(capped_result.stdout, short_result.stdout)

        self.json_response(self.obs(port, "overview", "--max-tokens", "3000", target=alpha), "ok")
        self.json_response(
            self.obs(port, "overview", "--max-tokens", "3000", target=beta),
            "partial", reason="scheduler_snapshot",
        )
        before = audit.read_bytes()
        self.empty_denial(self.obs(port, "overview", "--max-tokens", "1", target=alpha))
        self.assertEqual(audit.read_bytes(), before)

        for credentials in ({"build": alpha.build, "token": alpha.token}, {"token": alpha.token}):
            with self.subTest(credentials=sorted(credentials)):
                self.json_response(
                    self.obs(port, "overview", "--max-tokens", "3000", target=beta, **credentials),
                    "denied", reason="overview",
                )
        self.assertEqual(
            [(row["instance_id"], row["opcode"], row["status"])
             for row in audit_records(audit.read_bytes()[len(before):])],
            [("beta.sock", "Overview", "denied")] * 2,
        )

        first = self.open_probe(port, alpha, "initial")
        second = self.open_probe(port, beta, "initial")
        self.assertIs(type(first), int)
        self.assertGreater(first, 0)
        self.assertEqual(second, first)
        self.assertEqual(self.open_probe(port, alpha, "initial", ttl=5000), first)
        self.assertEqual(alpha.emit(17), b"recorded")
        self.assertEqual(beta.emit(99), b"recorded")

        drill = self.json_response(
            self.obs(port, "drill-down", "--lease", str(first), "--entity", "17:1",
                     "--max-tokens", "1500", target=alpha),
            "ok", budget=1500,
        )
        self.assertEqual(drill["data"]["entity"]["entity_id"], 17)
        sliced = self.obs(port, "causal-slice", "--lease", str(first), "--request-tag", "42",
                          "--max-tokens", "1500", target=alpha)
        self.json_response(sliced, "ok", budget=1500)
        self.assertIn(b'"task_handoff"', sliced.stdout)

        self.poll_ring(port, alpha, first, ALPHA_POLL, 17)
        self.poll_ring(port, beta, second, BETA_POLL, 99)
        self.close_ring(port, alpha, first, ALPHA_CLOSE)
        self.assertEqual(alpha.emit(18), b"inactive")
        self.assertEqual(beta.emit(100), b"recorded")
        self.json_response(
            self.obs(port, "causal-slice", "--lease", str(second), "--request-tag", "42",
                     "--max-tokens", "2000", target=beta),
            "partial", budget=2000, reason="scheduler_snapshot",
        )
        self.close_ring(port, beta, second, BETA_CLOSE)
        log = audit.read_bytes()
        self.assertTrue(check_audit_pairing(log), log.decode("utf-8"))

        blocked_path = self.work / "unwritable"
        blocked_path.mkdir()
        blocked = self.start_daemon(blocked_path, max_instances=1)
        limited = self.json_response(self.obs(blocked, "overview", "--max-tokens", "8192"),
                                     "partial", budget=800, reason="max_instances")
        self.assertEqual([row["instance_id"] for row in limited["data"]["instances"]], ["alpha.sock"])
        self.open_probe(blocked, alpha, "retry", status="denied")
        self.assertEqual(alpha.emit(17), b"inactive")
        retry = self.open_probe(port, alpha, "retry")
        self.close_probe(port, alpha, retry)

    def test_certificates_are_rejected_before_dispatch(self):
        self.start_target(self.uds, "alpha.sock", 0x11)
        audit = self.work / "tls.jsonl"
        port, daemon = self.launch_daemon(audit)
        self.json_response(self.obs(port, "overview", "--max-tokens", "8192"), "ok")
        baseline = audit.read_bytes()
        stderr_offset = daemon.stderr.stat().st_size

        request = catalog_request(2, 8192).encode()
        for certificate, alert in (
            ("untrusted", "ALERT_UNKNOWN_CA"),
            (None, "ALERT_CERTIFICATE_REQUIRED"),
            ("expired", "ALERT_CERTIFICATE_EXPIRED"),
        ):
            with self.subTest(certificate=certificate):
                context = self.certs.context(certificate)
                # A fast server close can hide the alert from the TLS client.
                with self.assertRaises(
                    (ssl.SSLError, BrokenPipeError, ConnectionResetError)
                ) as rejected:
                    with tls_client(port, context) as tls:
                        tls.sendall(request)
                        receive_frame(tls)
                error = rejected.exception
                if isinstance(error, ssl.SSLError) and not isinstance(error, ssl.SSLEOFError):
                    self.assertNotIsInstance(error, ssl.SSLCertVerificationError)
                    self.assertTrue((error.reason or "").endswith(alert), error)
        # A rejected handshake must leave the authenticated lanes usable.
        self.json_response(self.obs(port, "overview", "--max-tokens", "8192"), "ok")
        rejections = re.findall(
            rb"(?m)^\[obs\] TLS accept failed with status (-?\d+)$",
            daemon.stderr.read_bytes()[stderr_offset:],
        )
        # KEEL_TLS_VERIFICATION_FAILED for each rejected certificate exchange.
        self.assertEqual(rejections, [b"-3"] * 3, daemon.details())
        log = audit.read_bytes()
        self.assertTrue(log.startswith(baseline))
        records = audit_records(log[len(baseline):])
        self.assertEqual(
            [(row["peer_cn"], row["opcode"], row["request_id"], row["status"]) for row in records],
            [("keel-agent", "Overview", 1, "ok")],
        )

    def test_audit_pairs_request_id_and_instance(self):
        def record(instance, opcode, request_id, status):
            return json.dumps({
                "timestamp_ns": 1, "peer_cn": "keel-agent", "instance_id": instance,
                "opcode": opcode, "request_id": request_id, "status": status,
            }).encode("ascii") + b"\n"

        audit = b"".join((
            record("alpha.sock", "OpenLease", 1, "pending"),
            record("beta.sock", "OpenLease", 2, "pending"),
            record("beta.sock", "OpenLease", 2, "ok"),
            record("alpha.sock", "PollRing", ALPHA_POLL, "ok"),
            record("beta.sock", "PollRing", BETA_POLL, "ok"),
            record("alpha.sock", "CloseLease", ALPHA_CLOSE, "ok"),
            record("beta.sock", "CloseLease", BETA_CLOSE, "ok"),
        ))
        self.assertTrue(check_audit_pairing(audit + record("alpha.sock", "OpenLease", 1, "ok")))
        self.assertFalse(check_audit_pairing(audit + record("alpha.sock", "OpenLease", 3, "ok")))

    def assert_replayed(self, reply, lease):
        self.assertEqual((reply.opcode, reply.status, reply.flags), (OPEN_LEASE, OK, LEASE_REPLAYED))
        self.assertEqual(struct.unpack("<QQ", reply.payload)[0], lease)

    def test_probe_open_accepts_delayed_uds_reply(self):
        alpha = self.start_target(self.work, "alpha.sock", 0x11)

        @contextmanager
        def delay_reply(_reply):
            time.sleep(0.2)
            yield

        with target_relay(self.uds / alpha.path.name, alpha) as on_open:
            port = self.start_daemon(self.work / "slow.jsonl")
            on_open(delay_reply)
            lease = self.open_probe(port, alpha, "slow-target")
            self.close_probe(port, alpha, lease)

    def test_retry_after_audit_result_failure(self):
        alpha = self.start_target(self.work, "alpha.sock", 0x11)
        audit = self.work / "retry.jsonl"
        saved = self.work / "retry-saved.jsonl"

        @contextmanager
        def block_result(reply):
            self.assert_replayed(reply, first)
            audit.rename(saved)
            audit.mkdir()
            yield

        with target_relay(self.uds / alpha.path.name, alpha) as on_open:
            port = self.start_daemon(audit)
            first = self.open_probe(port, alpha, "audit-retry")
            on_open(block_result)
            self.open_probe(port, alpha, "audit-retry", status="denied")
            self.assertTrue(audit.is_dir())
            self.assertEqual([row["status"] for row in audit_records(saved.read_bytes())],
                             ["pending", "ok", "pending"])
            audit.rmdir()
            saved.rename(audit)
            self.assertEqual(alpha.emit(17), b"recorded")
            self.assertEqual(self.open_probe(port, alpha, "audit-retry"), first)
            self.close_probe(port, alpha, first)

    def test_expired_translated_replay_does_not_close_live_lease(self):
        alpha = self.start_target(self.work, "alpha.sock", 0x11)
        audit = self.work / "translated-replay.jsonl"

        @contextmanager
        def delay_result(reply):
            self.assert_replayed(reply, first)
            with audit.open("rb") as log:
                fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
                # Keep the server-side lease live while making the client round
                # trip longer than the daemon's reported remaining duration.
                time.sleep(0.15)

        with target_relay(self.uds / alpha.path.name, alpha) as on_open:
            port = self.start_daemon(audit)
            first = self.open_probe(port, alpha, "translated", ttl=1000)
            # The audit budget is 250 ms. Replay near expiry so a shorter
            # lock hold still consumes more than the translated duration.
            time.sleep(0.75)
            on_open(delay_result)
            self.open_probe(port, alpha, "translated", status="expired")
            self.assertEqual(alpha.emit(17), b"recorded")
            self.assertEqual(
                [(row["opcode"], row["status"]) for row in audit_records(audit.read_bytes())],
                [("OpenLease", "pending"), ("OpenLease", "ok")] * 2,
            )
            self.close_probe(port, alpha, first)

    def test_uds_ancestors_and_replaced_pinned_directory(self):
        lsof = require_command("lsof")
        parent = self.work / "ancestor"
        uds = parent / "uds"
        uds.mkdir(parents=True)
        parent.chmod(0o777)
        audit = self.work / "swap.jsonl"
        failed = run(self.daemon_command(uds, audit, 800, 64), self.work)
        self.assertEqual(failed.returncode, 1, transcript(failed))
        self.assertIn(b"trusted UDS ancestors", failed.stderr)

        parent.chmod(0o1777)
        original = self.start_target(uds, "alpha.sock", 0x33)
        replacement = parent / "replacement"
        replacement.mkdir()
        with unix_listener(os.fspath(replacement / "alpha.sock")) as impostor:
            port, daemon = self.launch_daemon(audit, uds=uds)
            self.json_response(self.obs(port, "overview", "--max-tokens", "3000", target=original), "ok")
            baseline = audit.read_bytes()
            with ThreadPoolExecutor(1) as worker:
                with audit.open("rb") as log:
                    fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    request = worker.submit(
                        self.open_probe, port, original, "directory-swap", status="unavailable",
                    )
                    # OpenLease opens the audit log after validating the manifest.
                    # Hold the append lock until the directory has been replaced.
                    command = [lsof, "-a", "-p", str(daemon.process.pid), "-F", "f", "--", audit]
                    deadline = time.monotonic() + IO_TIMEOUT
                    while (remaining := deadline - time.monotonic()) > 0:
                        self.assertIsNone(daemon.process.poll(), daemon.details())
                        opened = run(command, self.work, timeout=remaining)
                        if opened.returncode == 0:
                            self.assertRegex(opened.stdout, rb"(?m)^f[0-9]+$")
                            break
                        self.assertEqual((opened.returncode, opened.stderr), (1, b""), transcript(opened))
                        if request.done():
                            request.result()
                            self.fail("OpenLease completed before the pending audit append")
                        time.sleep(0.02)
                    else:
                        self.fail(f"timed out waiting for keel-obsd to open {audit}\n{daemon.details()}")

                    self.assertEqual(audit.read_bytes(), baseline)
                    uds.rename(parent / "original")
                    replacement.rename(uds)
                self.assertIsNone(request.result(timeout=COMMAND_TIMEOUT))

            updated = audit.read_bytes()
            self.assertTrue(updated.startswith(baseline))
            self.assertEqual(
                [(row["peer_cn"], row["instance_id"], row["opcode"], row["request_id"], row["status"])
                 for row in audit_records(updated[len(baseline):])],
                [("keel-agent", "alpha.sock", "OpenLease", 1, "pending"),
                 ("keel-agent", "alpha.sock", "OpenLease", 1, "unavailable")],
            )
            self.assertEqual(original.emit(17), b"inactive")
            impostor.setblocking(False)
            try:
                connection, _ = impostor.accept()
            except BlockingIOError:
                return
            with connection:
                connection.settimeout(IO_TIMEOUT)
                self.assertEqual(connection.recv(1), b"")

    def test_audit_append_recovery_and_short_write(self):
        alpha = self.start_target(self.uds, "alpha.sock", 0x11)
        audit = self.work / "recovery.jsonl"
        limit = 4096
        # Leave enough room to repair the tail and append an Overview record,
        # followed by only a prefix of the larger pending OpenLease record.
        existing = b'{"status":"existing","padding":"' + b"x" * 3900 + b'"}\n'
        audit.write_bytes(existing + b'{"status":"' + b"x" * 5000)
        port = self.start_daemon(audit, file_limit=limit)
        self.json_response(self.obs(port, "overview", "--max-tokens", "8192"), "ok")
        repaired = audit.read_bytes()
        self.assertTrue(repaired.startswith(existing))
        self.assertEqual(len(audit_records(repaired)), 2)
        self.assertIn(limit - len(repaired), range(1, 64))
        self.open_probe(port, alpha, "short-write", status="denied")
        self.assertEqual(alpha.emit(17), b"inactive")
        self.assertEqual(audit.read_bytes(), repaired)

        # Free space in the same log to let the same daemon retry.
        audit.write_bytes(b'{"status":"existing"}\n' + repaired[len(existing):])
        lease = self.open_probe(port, alpha, "short-write")
        self.close_probe(port, alpha, lease)
        records = audit_records(audit.read_bytes())
        self.assertEqual(len(records), 5)
        self.assertEqual([(row["opcode"], row["status"]) for row in records[2:]],
                         [("OpenLease", "pending"), ("OpenLease", "ok"), ("CloseLease", "ok")])

    def test_utf8_instance_names(self):
        valid = self.start_target(self.uds, "\u00c3.sock", 0x44)
        invalid_path = os.fsencode(self.uds) + b"/\xc3.sock"
        try:
            invalid = unix_listener(invalid_path)
        except OSError as error:
            # APFS can reject the malformed pathname before discovery.
            self.assertEqual(error.errno, errno.EILSEQ)
        else:
            self.addCleanup(invalid.close)
        port = self.start_daemon(self.work / "utf8.jsonl")
        catalog = self.json_response(self.obs(port, "overview", "--max-tokens", "8192"), "ok")
        instances = catalog["data"]["instances"]
        self.assertEqual([(row["instance_id"], row["status"]) for row in instances], [("\u00c3.sock", "ok")])
        self.json_response(self.obs(port, "overview", "--max-tokens", "3000", target=valid), "ok")

        for request_id, invalid_id in enumerate(
            (b"\xc3.sock", b"\xc0\xaf.sock", b"\xed\xa0\x80.sock", b"\xf4\x90\x80\x80.sock"),
            start=700,
        ):
            with self.subTest(instance=invalid_id):
                self.assertEqual(self.route(port, invalid_id, OVERVIEW, request_id, valid.build + valid.token,
                                            status=BAD_REQUEST), b"")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("obsd", type=Path, nargs="?", help="path to the built keel-obsd")
    parser.add_argument("--kova", type=Path, help="path to the built kova client")
    parser.add_argument("--stub-library", type=Path, help="path to the built libkova_rt_obs_stub.a")
    options, unittest_args = parser.parse_known_args()
    ObsdMtlsTests.daemon_path = options.obsd.absolute() if options.obsd is not None else None
    ObsdMtlsTests.compiler_path = options.kova.absolute() if options.kova is not None else None
    ObsdMtlsTests.stub_library = options.stub_library
    unittest.main(argv=[sys.argv[0], *unittest_args], verbosity=2)
