#!/usr/bin/env python3
"""Exercise the Kova observability daemon and CLI over loopback mTLS."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
import zlib

MAGIC = 0x53424F4B
HEADER = struct.Struct("<IHHIIQII")
BUILD = bytes.fromhex("22" * 32)
TOKEN = bytes.fromhex("11" * 32)
AUTH = BUILD + TOKEN

OK, PARTIAL, UNAVAILABLE, DENIED, EXPIRED, BAD_REQUEST = range(6)
MANIFEST, OVERVIEW, OPEN, DRILL, SLICE, CLOSE, POLL = range(1, 8)
ROUTE, CATALOG, DURATION = 1, 2, 4
ADMISSION, FRESH, REPLAYED = 0x100, 0x200, 0x400
INSTANCE = "control.sock"
LEASE = 37
TAG = 81
MANIFEST_BODY = BUILD + b"".join(
    struct.pack("<IHBB", site, site, 7, 6 if site in (17, 18) else 4)
    for site in range(1, 29)
)
ENTITY = struct.Struct("<QQQIIIHHIII4I")
EVENT = struct.Struct("<QQQIIIHHQQQ")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def command(openssl, *args, cwd):
    result = subprocess.run([openssl, *args], cwd=cwd, capture_output=True, text=True, timeout=15)
    require(result.returncode == 0, result.stderr)


def certificates(root, openssl):
    # LibreSSL can otherwise encode explicit parameters that TLS verifiers reject.
    ec_key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
              "-pkeyopt", "ec_param_enc:named_curve")
    for name in ("ca", "rogue-ca"):
        command(openssl, "req", "-x509", *ec_key,
                "-nodes", "-days", "2", "-subj", f"/CN={name}", "-keyout", f"{name}.key",
                "-out", f"{name}.pem", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=root)
    (root / "index").write_text("")
    (root / "serial").write_text("01\n")
    (root / "ca.cnf").write_text(
        "[ca]\ndefault_ca=issuer\n[issuer]\nunique_subject=no\ndatabase=index\n"
        "serial=serial\nnew_certs_dir=.\ndefault_md=sha256\ndefault_days=1\npolicy=policy\n"
        "[policy]\ncommonName=supplied\n[server]\nbasicConstraints=CA:FALSE\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n"
        "[client]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=clientAuth\n")
    specs = [("server", "keel-obsd", "ca", "server"),
             ("trusted", "keel-agent", "ca", "client"),
             ("wrong-name", "other-agent", "ca", "client"),
             ("duplicate-name", "keel-agent/CN=keel-agent", "ca", "client"),
             ("expired", "keel-agent", "ca", "client"),
             ("expired-server", "keel-obsd", "ca", "server"),
             ("wrong-purpose", "keel-agent", "ca", "server"),
             ("rogue", "keel-agent", "rogue-ca", "client")]
    for name, cn, ca, purpose in specs:
        command(openssl, "req", "-new", *ec_key, "-nodes",
                "-subj", f"/CN={cn}", "-keyout", f"{name}.key", "-out", f"{name}.csr", cwd=root)
        dates = ["-startdate", "20010101000000Z", "-enddate", "20010102000000Z"] if "expired" in name else []
        command(openssl, "ca", "-batch", "-notext", "-config", "ca.cnf", "-cert", f"{ca}.pem",
                "-keyfile", f"{ca}.key", "-extensions", purpose, "-in", f"{name}.csr",
                "-out", f"{name}.pem", *dates, cwd=root)


class Frame(NamedTuple):
    opcode: int
    payload: bytes = b""
    flags: int = 0
    request_id: int = 42
    status: int = OK

    def encode(self):
        header = HEADER.pack(MAGIC, 1, self.opcode, len(self.payload),
                             self.flags, self.request_id, self.status, 0)
        return header[:28] + struct.pack("<I", zlib.crc32(header + self.payload)) + self.payload


def exact(stream, size):
    result = bytearray()
    while len(result) < size:
        chunk = stream.recv(size - len(result))
        require(chunk, "truncated wire frame")
        result.extend(chunk)
    return bytes(result)


def receive_frame(stream):
    header = exact(stream, HEADER.size)
    magic, version, op, size, flags, request_id, status, checksum = HEADER.unpack(header)
    require((magic, version) == (MAGIC, 1) and size <= 65536, "wire header")
    body = exact(stream, size)
    require(zlib.crc32(header[:28] + bytes(4) + body) == checksum, "wire CRC")
    return Frame(op, body, flags, request_id, status)


def evidence(entities=(), events=(), shards=(), dropped=0):
    build = BUILD.hex().encode("ascii")
    return (
        struct.pack("<QQQHHHH", 100, 1_000_000, dropped,
                    len(shards), len(entities), len(events), len(build))
        + build + b"".join((*shards, *entities, *events))
    )


def entity(entity_id=555, generation=7):
    return ENTITY.pack(entity_id, 100, 0, generation, 0, 456, 0, 2, 0, 0, 4, 11, 12, 13, 14)


def event(row, request_tag=TAG):
    return EVENT.pack(100 + row, 1000 + row, request_tag, 1, 4, 0, 10, 0, 0, 0, 0)


def instance_clock_ns():
    if os.name == "posix":
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    return time.monotonic_ns()


class Instance:
    """A scripted local instance reached through the daemon's normal UDS routing."""

    def __init__(self, directory):
        self.path = directory / INSTANCE
        self.operations = []
        self.deadline = 0
        self.key = None
        self.close_status = OK
        self.close_check = None
        self.slice_status = OK
        self.slice_payload = evidence(events=[event(i) for i in range(70)], dropped=3)
        self.detail_payload = evidence(entities=[entity()])
        self.overview_payload = self.detail_payload
        self.poll_replies = []
        self.windowed_poll = False

    def reply(self, request):
        op, body, flags, request_id, status = request
        require(status == OK, "instance received response as request")
        if op == MANIFEST:
            require(not body and not flags, "manifest request shape")
            return Frame(op, MANIFEST_BODY, request_id=request_id)
        self.operations.append(op)
        if body[:64] != AUTH:
            return Frame(op, request_id=request_id, status=DENIED)
        require(flags == (ADMISSION if op == OPEN else 0), "instance request flags")
        if op == OVERVIEW:
            return Frame(op, self.overview_payload, request_id=request_id)
        if op == OPEN:
            require(len(body) >= 112, "open request shape")
            key = body[64:80]
            ttl, site, count = struct.unpack_from("<QII", body, 80)
            require(site == 11 and len(body) == 96 + 16 * count, "open plan encoding")
            require(ttl > 0 and count > 0, "open TTL and instruction count")
            now = instance_clock_ns()
            admission = REPLAYED if key == self.key and now < self.deadline else FRESH
            if admission == FRESH:
                self.key = key
                self.deadline = now + ttl
            return Frame(op, struct.pack("<QQ", LEASE, self.deadline), admission, request_id)
        if op == CLOSE and self.close_check is not None:
            self.close_check()
        require(len(body) >= 72, "lease request shape")
        lease, = struct.unpack_from("<Q", body, 64)
        if lease != LEASE or instance_clock_ns() >= self.deadline:
            return Frame(op, request_id=request_id, status=EXPIRED)
        if op == CLOSE:
            if self.close_status == OK:
                self.deadline = 0
            return Frame(op, request_id=request_id, status=self.close_status)
        if op == DRILL:
            return Frame(op, self.detail_payload, request_id=request_id)
        if op == SLICE:
            return Frame(op, self.slice_payload, request_id=request_id, status=self.slice_status)
        require(op == POLL, f"unexpected instance opcode {op}")
        require(len(body) in (80, 84), "poll request shape")
        if len(body) == 84:
            require(struct.unpack_from("<I", body, 80)[0] == 1, "poll window mode")
            if not self.windowed_poll:
                return Frame(op, request_id=request_id, status=BAD_REQUEST)
        status, payload = self.poll_replies.pop(0) if self.poll_replies else (UNAVAILABLE, b"")
        return Frame(op, payload, request_id=request_id, status=status)

    @contextmanager
    def listening(self):
        failures = []
        stopped = threading.Event()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(self.path))
            if os.name == "posix":
                self.path.chmod(0o600)
            listener.listen()
            listener.settimeout(0.1)

            def serve():
                while not stopped.is_set():
                    try:
                        stream, _ = listener.accept()
                    except socket.timeout:
                        continue
                    with stream:
                        stream.settimeout(2)
                        try:
                            request = receive_frame(stream)
                            stream.sendall(self.reply(request).encode())
                        except Exception as error:
                            failures.append(error)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            try:
                yield self
            finally:
                stopped.set()
                worker.join(timeout=3)
        require(not worker.is_alive(), "instance fixture did not stop")
        require(not failures, f"instance fixture failed: {failures!r}")


def tls_args(root, identity="trusted", ca="ca"):
    return ("--cert", root / f"{identity}.pem", "--key", root / f"{identity}.key",
            "--ca", root / f"{ca}.pem")


@contextmanager
def daemon(executable, root, certs, uds, identity="server"):
    audit = root / "daemon.jsonl"
    command = [executable, "--listen", "127.0.0.1:0", "--uds-dir", uds,
               *tls_args(certs, identity), "--audit-log", audit]
    with (root / "daemon.stderr").open("w+b") as stderr:
        env = {"KEEL_OBS_DEBUG": "1", **os.environ}
        with subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=stderr) as process:
            ready = Queue()
            reader = threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True)
            reader.start()
            try:
                try:
                    line = ready.get(timeout=10)
                except Empty:
                    line = b""
                match = re.fullmatch(rb"(?:kova|keel)-obsd listening on port ([0-9]+)\r?\n", line)
                if not match:
                    stderr.seek(0)
                    raise AssertionError(f"daemon startup failed: {line!r} {stderr.read()!r}")
                port = int(match[1])
                require(0 < port < 65536, f"invalid daemon listen port: {port}")
                yield port, audit
                require(process.poll() is None, f"daemon exited unexpectedly: {process.returncode}")
            except Exception as error:
                stderr.seek(0)
                error.add_note(f"keel-obsd exit status: {process.poll()!r}\nkeel-obsd stderr: {stderr.read()!r}")
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=4)
                        raise AssertionError("daemon did not stop after termination")
                reader.join(timeout=2)
                if os.environ.get("KEEL_OBS_DEBUG") == "1":
                    stderr.seek(0)
                    print(f"keel-obsd exit status: {process.returncode!r}\nkeel-obsd stderr: {stderr.read()!r}",
                          file=sys.stderr)


@contextmanager
def tls_connection(root, port, identity="trusted", ca="ca", hostname="127.0.0.1",
                   tls12=False, handshake_delay=0):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(str(root / f"{ca}.pem"))
    if identity is not None:
        context.load_cert_chain(str(root / f"{identity}.pem"), str(root / f"{identity}.key"))
    if tls12:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
        if handshake_delay:
            time.sleep(handshake_delay)
        with context.wrap_socket(raw, server_hostname=hostname) as stream:
            yield stream


def cli(compiler, root, *arguments, code=0):
    env = {key: value for key, value in os.environ.items()
           if key not in {"KEEL_OBS_BUILD_ID", "KEEL_OBS_TARGET", "KEEL_OBS_TOKEN"}}
    result = subprocess.run([compiler, "obs", *arguments], cwd=root, env=env,
                            capture_output=True, encoding="utf-8", timeout=10)
    require(result.returncode == code, f"{result.args} exited {result.returncode}, expected {code}\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}")
    return result


def document(result):
    response = json.loads(result.stdout)
    size = len(result.stdout.rstrip("\n").encode("utf-8"))
    require(response["budget"]["bytes_used"] == response["budget"]["tokens_used"] == size,
            "self-inclusive byte and token counts")
    return response


def instance_args(root, certs, port, token=TOKEN):
    return ("--target", f"https://127.0.0.1:{port}/{INSTANCE}", *tls_args(certs),
            "--token", token.hex(), "--audit", root / "client.jsonl", "--json")


def plan_file(root):
    plan = root / "plan.json"
    plan.write_text(json.dumps({"site_id": 11, "instructions": [{"op": 2, "imm": 1}, {"op": 13}]}),
                    encoding="ascii")
    return plan


def open_args(root, key="pages", ttl="30s"):
    return ("probe", "open", "--plan", plan_file(root), "--idempotency-key", key, "--ttl", ttl)


def rejected(request, certs, port, **credentials):
    try:
        with tls_connection(certs, port, **credentials) as stream:
            stream.sendall(request)
            require(stream.recv(1) == b"", "rejected connection received application bytes")
    except (ssl.SSLError, ConnectionError):
        pass


def run(root, compiler, obsd, openssl):
    certs = root / "certs"
    certs.mkdir()
    certificates(certs, openssl)
    uds = root / "uds"
    uds.mkdir(mode=0o700)
    with Instance(uds).listening() as instance, daemon(obsd, root, certs, uds) as (port, audit):
        target = f"https://127.0.0.1:{port}"
        options = instance_args(root, certs, port)
        request = Frame(OVERVIEW, struct.pack("<Q", 1200), CATALOG).encode()
        # A connected client has its own TLS budget beyond the idle accept poll.
        with tls_connection(certs, port, handshake_delay=0.35) as stream:
            for offset in range(0, len(request), 7):
                stream.sendall(request[offset:offset + 7])
            reply = receive_frame(stream)
            require((reply.opcode, reply.request_id, reply.flags, reply.status) == (OVERVIEW, 42, 0, OK),
                    "fragmented catalog request")
            require(stream.recv(1) == b"", "daemon sends one reply per connection")
        catalog = document(cli(compiler, root, "overview", "--target", target, *tls_args(certs)))
        require([row["instance_id"] for row in catalog["data"]["instances"]] == [INSTANCE], "catalog route")
        overview = document(cli(compiler, root, "overview", *options))
        require(overview["data"]["candidates"][0]["entity_id"] == 555, "routed overview")
        if os.name == "posix":
            direct = document(cli(compiler, root, "overview", "--target", instance.path,
                                  "--token", TOKEN.hex()))
            require(direct["data"]["candidates"] == overview["data"]["candidates"], "direct UDS overview")
        bad_token = instance_args(root, certs, port, bytes.fromhex("10" * 32))
        require(document(cli(compiler, root, "overview", *bad_token, code=1))["status"] == "denied",
                "instance token rejection")
        require(document(cli(compiler, root, "overview", *options, "--build-id", "23" * 32,
                             code=1))["status"] == "denied", "instance build ID rejection")
        for identity in (None, "rogue", "expired", "duplicate-name", "wrong-purpose"):
            rejected(request, certs, port, identity=identity)
        rejected(request, certs, port, ca="rogue-ca")
        rejected(request, certs, port, hostname="localhost")
        rejected(request, certs, port, tls12=True)
        cli(compiler, root, "overview", "--target", target, *tls_args(certs, ca="rogue-ca"), code=2)

        invalid_crc = request[:28] + bytes(4) + request[32:]
        oversize = HEADER.pack(MAGIC, 1, OVERVIEW, 65537, CATALOG, 42, OK, 0)
        for malformed in (invalid_crc, oversize):
            rejected(malformed, certs, port)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as stalled:
            require(stalled.recv(1) == b"", "TLS handshake timeout")
        with tls_connection(certs, port) as stalled:
            stalled.sendall(request[:5])
            require(stalled.recv(1) == b"", "wire frame timeout")

        admitted = document(cli(compiler, root, *open_args(root), *options))
        deadline = instance.deadline
        replayed = document(cli(compiler, root, *open_args(root), *options))
        require(admitted["data"]["lease_id"] == replayed["data"]["lease_id"] == LEASE, "lease replay")
        require(instance.deadline == deadline, "lease replay preserves the deadline")
        detail = document(cli(compiler, root, "drill-down", "--lease", str(LEASE),
                              "--entity", "555:7", *options))
        require(detail["data"]["entity"]["entity_id"] == 555, "leased entity detail")
        closed = document(cli(compiler, root, "probe", "close", "--lease", str(LEASE), *options))
        require(closed["status"] == "ok" and instance.deadline == 0, "remote lease released")
        records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        require(any(row.get("opcode") == "CloseLease" and row["status"] == "ok" for row in records),
                "daemon audit recorded successful close")
        client_audit = (root / "client.jsonl").read_text(encoding="utf-8")
        require('"action":"open_lease"' in client_audit and TOKEN.hex() not in client_audit,
                "durable client audit without credentials")

    invalid_server = root / "expired-server"
    invalid_server.mkdir()
    with daemon(obsd, invalid_server, certs, uds, identity="expired-server") as (port, _):
        cli(compiler, root, "overview", "--target", f"https://127.0.0.1:{port}",
            *tls_args(certs), code=2)


def temporary_root(prefix):
    return tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp" if os.name == "posix" else None)


def executable(name):
    found = shutil.which(os.fspath(name))
    if found is None:
        raise argparse.ArgumentTypeError(f"executable not found: {name}")
    return Path(found).resolve()


def default_openssl():
    if configured := os.environ.get("OPENSSL"):
        return configured
    if sys.platform == "darwin":
        for prefix in ("/opt/homebrew", "/usr/local"):
            if found := shutil.which(f"{prefix}/opt/openssl@3/bin/openssl"):
                return found
    return "openssl"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", required=True, type=executable)
    parser.add_argument("--obsd", required=True, type=executable)
    parser.add_argument("--openssl", default=default_openssl(), type=executable)
    parser.add_argument("--require-windows", action="store_true")
    args = parser.parse_args()
    if args.require_windows and sys.platform != "win32":
        parser.error("Windows acceptance requires native Windows execution")
    with temporary_root("kodwu-") as directory:
        run(Path(directory), args.kova, args.obsd, args.openssl)
    print("obsd_mtls_tests: authenticated control and rejection checks passed", flush=True)


if __name__ == "__main__":
    main()
