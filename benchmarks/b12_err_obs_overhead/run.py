"""Quantify Keel v1.0 error-path and live observability overhead."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import selectors
import shutil
import signal
import socket
import ssl
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import NamedTuple
import zlib


SUITE_PATH = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = REPO_ROOT
SUITE = "b12_err_obs_overhead"
DARWIN_TIME = Path("/usr/bin/time")

ERROR_RATES = (0, 1, 10, 50)
ERROR_PROFILES = ("keel-o3", "rust-release", "go", "cpp-expected", "cpp-exceptions")
ERROR_LABELS = {
    "keel-o3": "Keel -O3",
    "rust-release": "Rust release",
    "go": "Go",
    "cpp-expected": "C++ std::expected",
    "cpp-exceptions": "C++ try/catch",
}
FULL_ERROR_CALLS = 5_000_000
SMOKE_ERROR_CALLS = 200_000

HTTP_PROFILES = ("off", "stub_idle", "live_obsd")
HTTP_LABELS = {
    "off": "obs=off",
    "stub_idle": "obs=stub_idle",
    "live_obsd": "obs=live_obsd",
}
FULL_HTTP_REQUESTS = 10_000
SMOKE_HTTP_REQUESTS = 2_000
HTTP_CONNECTIONS = 32
HTTP_WARMUP_PER_CONNECTION = 16
HTTP_METRICS = (
    "qps",
    "elapsed_ms",
    "p50_ns",
    "p99_ns",
    "p999_ns",
    "max_ns",
    "server_peak_rss_bytes",
    "observed_events",
    "poll_requests",
)
DELTA_METRICS = ("qps", "p50_ns", "p99_ns", "p999_ns", "server_peak_rss_bytes")
ERROR_COUNTERS = ("calls", "rate", "ok", "err", "checksum", "elapsed_ns")

REQUIRED_PROVENANCE = {
    "git_head_sha",
    "git_dirty",
    "kova_sha256",
    "libkeel_rt_sha256",
    "platform",
    "cpu",
    "logical_cpus",
    "memory_bytes",
    "rounds",
    "warmup",
    "smoke",
    "timestamp_utc",
    "toolchains",
}

OBS_MAGIC = 0x53424F4B
OBS_VERSION = 1
OBS_HEADER = struct.Struct("<IHHIIQII")
OBS_HEADER_BYTES = OBS_HEADER.size
OBS_OP_MANIFEST = 1
OBS_OP_OVERVIEW = 2
OBS_OP_OPEN_LEASE = 3
OBS_OP_CLOSE_LEASE = 6
OBS_OP_POLL_RING = 7
OBS_STATUS_OK = 0
OBS_STATUS_PARTIAL = 1
OBS_CLUSTER_OVERVIEW = 2
OBS_INSTANCE_ROUTE = 1
OBS_PAGE_MAX = 16
OBS_EVENT_BYTES = 64
OBS_BUILD_BYTES = 32
OBS_TOKEN_BYTES = 32
OBS_IO_COMPLETE_SITE = 27
OBS_PRED_CONST_I64 = 2
OBS_PRED_RET = 13
OBS_LEASE_TTL_NS = 30_000_000_000
OBS_INSTRUCTION = struct.Struct("<BBBBiq")

PROVENANCE_PATTERN = re.compile(
    r"^## Provenance\n\n```json\n(.*?)\n```\n\n"
    r"Report JSON SHA-256 `([0-9a-f]{64})`$",
    re.M | re.S,
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def command(args, *, env=None, cwd=None, timeout=180):
    rendered = [str(item) for item in args]
    try:
        result = subprocess.run(
            rendered,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{' '.join(rendered)} timed out after {timeout}s") from error
    if result.returncode != 0:
        stdout = result.stdout.decode(errors="replace")[:3000]
        stderr = result.stderr.decode(errors="replace")[:7000]
        raise ValueError(
            f"{' '.join(rendered)} exited {result.returncode}\n{stdout}{stderr}"
        )
    return result


def value(*args, env=None):
    return command(args, env=env).stdout.decode().strip()


def probe_value(args, *, env=None, fallback="unavailable"):
    try:
        result = subprocess.run(
            [str(item) for item in args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return fallback
    text = result.stdout.decode(errors="replace").strip()
    return text if result.returncode == 0 and text else fallback


def executable(path, label):
    candidate = Path(path).expanduser().resolve()
    require(candidate.is_file() and os.access(candidate, os.X_OK),
            f"{label} is not an executable file: {candidate}")
    return candidate


def compiler_candidates():
    candidates = []
    kova_bin = os.environ.get("KOVA_BIN")
    if kova_bin:
        candidates.append(Path(kova_bin).expanduser())
    roots = [REPO_ROOT]
    external_root = os.environ.get("KOVA_ROOT") or os.environ.get("KEEL_ROOT")
    if external_root:
        roots.append(Path(external_root).expanduser())
    for root in roots:
        candidates.extend((
            root / "build/kova",
            root / "build/macos-arm64-release/kova",
        ))
    return tuple(candidates)


def default_kova():
    candidates = compiler_candidates()
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise ValueError(
        "cannot find kova; pass --kova, set KOVA_BIN, or build one under "
        f"{ROOT / 'build/kova'}"
    )


def adjacent_artifact(kova, names, *, installed_first=False):
    adjacent = kova.parent
    installed = kova.parent.parent / "lib"
    directories = (
        (installed, adjacent) if installed_first else (adjacent, installed)
    )
    for directory in directories:
        for name in names:
            candidate = directory / name
            if candidate.is_file():
                return candidate.resolve()
    raise ValueError(f"cannot find any of {', '.join(names)} next to {kova}")


def runtime_archive(kova):
    return adjacent_artifact(kova, ("libkeel_rt.a",), installed_first=True)


def obs_runtime_archive(kova):
    return adjacent_artifact(kova, ("libkeel_rt_obs_stub.a",))


def runtime_headers(kova):
    candidates = (kova.parent.parent / "include", ROOT / "runtime/abi/include")
    for candidate in candidates:
        if (candidate / "keel/runtime/rt_obs_stub.h").is_file():
            return candidate.resolve()
    raise ValueError(f"cannot find keel/runtime/rt_obs_stub.h under {candidates[0]} or {candidates[1]}")


def suite_digest():
    digest = hashlib.sha256()
    for path in sorted(SUITE_PATH.rglob("*")):
        relative = path.relative_to(SUITE_PATH)
        if path.name in {"results.json", "results.md"}:
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        if path.is_file():
            digest.update(relative.as_posix().encode() + b"\0")
            digest.update(path.read_bytes())
    return digest.hexdigest()


def environment(work):
    # Never let a parent benchmark's instrumentation settings leak into a row.
    inherited = {
        key: item for key, item in os.environ.items()
        if not key.startswith("BENCH_") and not key.startswith("KEEL_OBS_")
    }
    return {
        **inherited,
        "LC_ALL": "C",
        "TMPDIR": str(work),
        "GOCACHE": str(work / "go-cache"),
        "GOMODCACHE": str(work / "go-mod-cache"),
        "GOPATH": str(work / "go"),
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GOWORK": "off",
        "GO111MODULE": "off",
        "GOFLAGS": "",
        "GOOS": "darwin",
        "GOARCH": "arm64",
        "CGO_ENABLED": "0",
        "GOGC": "100",
        "GOMEMLIMIT": "off",
        "GOMAXPROCS": str(os.cpu_count() or 1),
        "GODEBUG": "",
    }


def rss_bytes(stderr):
    match = re.search(rb"^\s*(\d+)\s+maximum resident set size\s*$", stderr, re.M)
    require(match, f"missing Darwin time(1) Peak RSS\n{stderr.decode(errors='replace')[:3000]}")
    return int(match[1])


def timed_program(program, env, *, timeout=180):
    started = time.perf_counter_ns()
    result = command((DARWIN_TIME, "-l", program), env=env, timeout=timeout)
    wall_ns = time.perf_counter_ns() - started
    return result.stdout.decode(), rss_bytes(result.stderr), wall_ns


def expected_counts(calls, rate):
    blocks, remainder = divmod(calls, 100)
    errors = blocks * rate + min(remainder, rate)
    return calls - errors, errors


def expected_checksum(calls, rate):
    blocks, remainder = divmod(calls, 100)
    successes = 100 - rate
    block_constant = rate + successes * 7 + 3 * sum(range(rate, 100))
    total = blocks * block_constant
    total += successes * 300 * blocks * (blocks - 1) // 2
    remainder_base = blocks * 100
    total += min(remainder, rate)
    total += sum(
        3 * (remainder_base + index) + 7 for index in range(rate, remainder)
    )
    return total


def parse_error_line(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    require(len(lines) == 1, f"error workload emitted {len(lines)} non-empty lines")
    parts = lines[0].split()
    require(len(parts) == len(ERROR_COUNTERS), f"invalid error workload row: {lines[0]!r}")
    parsed = {}
    for expected_name, item in zip(ERROR_COUNTERS, parts):
        key, separator, raw = item.partition("=")
        require(separator and key == expected_name and raw, f"invalid error workload field: {item!r}")
        parsed[key] = int(raw)
    require(parsed["elapsed_ns"] > 0, "error workload reported a non-positive duration")
    return parsed


def rotated(items, offset):
    if not items:
        return tuple()
    shift = offset % len(items)
    return tuple(items[shift:]) + tuple(items[:shift])


def metric_stats(samples, key):
    values = [sample[key] for sample in samples]
    require(values, f"no measurements for {key}")
    return {
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "rounds": values,
    }


def percent_delta(profile, baseline):
    require(baseline != 0, "cannot compute a percentage delta from a zero baseline")
    return (profile - baseline) * 100.0 / baseline


def build_error_programs(kova, work, env):
    # Stage the legacy fixture with the same migration used by the Windows benchmarks.
    keel_source = work / "main.kova"
    shutil.copyfile(SUITE_PATH / "err_path/main.kova", keel_source)
    command([sys.executable, ROOT / "scripts/migrate_v042_syntax.py", "apply", keel_source],
            env=env, cwd=work)
    binaries = {
        "keel-o3": work / "err-keel-o3",
        "rust-release": work / "err-rust-release",
        "go": work / "err-go",
        "cpp-expected": work / "err-cpp-expected",
        "cpp-exceptions": work / "err-cpp-exceptions",
    }
    specs = {
        "keel-o3": [kova, "build", keel_source, "-O3",
                    "-o", binaries["keel-o3"]],
        "rust-release": ["rustc", "--edition=2024", "-C", "opt-level=3",
                         "-C", "debug-assertions=no",
                         SUITE_PATH / "err_path/main.rs", "-o", binaries["rust-release"]],
        "go": ["go", "build", "-trimpath", "-o", binaries["go"],
               SUITE_PATH / "err_path/main.go"],
        "cpp-expected": ["clang++", "-std=c++23", "-O3", "-Wall", "-Wextra",
                         "-Werror", SUITE_PATH / "err_path/main_expected.cpp",
                         "-o", binaries["cpp-expected"]],
        "cpp-exceptions": ["clang++", "-std=c++23", "-O3", "-Wall", "-Wextra",
                           "-Werror", SUITE_PATH / "err_path/main_exceptions.cpp",
                           "-o", binaries["cpp-exceptions"]],
    }
    for profile, spec in specs.items():
        if profile != "keel-o3" and not shutil.which(spec[0], path=env.get("PATH")):
            print(f"{spec[0]} unavailable: skipping {profile} baseline", file=sys.stderr)
            del binaries[profile]
            continue
        print(f"build error profile {profile}", file=sys.stderr, flush=True)
        command(spec, env=env, cwd=work)
    return binaries


def measure_error_workload(binaries, calls, rounds, warmup, env):
    samples = []
    for rate_index, rate in enumerate(ERROR_RATES):
        ok, errors = expected_counts(calls, rate)
        checksum = expected_checksum(calls, rate)
        for round_index in range(-warmup, rounds):
            tag = "warmup" if round_index < 0 else f"round {round_index + 1}"
            for profile in rotated(tuple(binaries), rate_index + max(round_index, 0)):
                print(
                    f"error rate={rate}% {profile} {tag}",
                    file=sys.stderr,
                    flush=True,
                )
                run_env = {
                    **env,
                    "BENCH_ERR_CALLS": str(calls),
                    "BENCH_ERR_RATE": str(rate),
                }
                stdout, rss, wall_ns = timed_program(binaries[profile], run_env)
                data = parse_error_line(stdout)
                actual_ok, actual_errors = expected_counts(calls, rate)
                require(
                    data["calls"] == calls and data["rate"] == rate,
                    f"{profile} rate={rate}% reported the wrong inputs: {data}",
                )
                require(
                    (actual_ok, actual_errors, data["checksum"])
                    == (data["ok"], data["err"], checksum)
                    == (ok, errors, checksum),
                    f"{profile} rate={rate}% parity mismatch: expected "
                    f"ok={ok} err={errors} checksum={checksum}, got {data}",
                )
                if round_index < 0:
                    continue
                samples.append({
                    "profile": profile,
                    "rate": rate,
                    "round": round_index + 1,
                    "calls": calls,
                    "ok": data["ok"],
                    "err": data["err"],
                    "checksum": data["checksum"],
                    "elapsed_ns": data["elapsed_ns"],
                    "ns_per_call": data["elapsed_ns"] / calls,
                    "wall_ns": wall_ns,
                    "wall_ms": wall_ns / 1e6,
                    "peak_rss_bytes": rss,
                })
    return samples


def build_http_programs(kova, work, env, headers):
    bridge_source = SUITE_PATH / "obs_overhead/obs_bridge.c"
    server_source = SUITE_PATH / "obs_overhead/server.kova"
    loadgen_source = SUITE_PATH / "obs_overhead/loadgen.go"
    bridge_off = work / "obs_bridge_off.o"
    bridge_obs = work / "obs_bridge_obs.o"
    server_off = work / "server-off"
    server_stub = work / "server-stub"
    loadgen = work / "loadgen"

    print("build observability bridge", file=sys.stderr, flush=True)
    command([
        "clang", "-std=c11", "-O3", "-D_DARWIN_C_SOURCE", "-Wall", "-Wextra",
        "-Werror", "-DBENCH_OBS_DISABLED=1", "-I", headers,
        "-c", bridge_source, "-o", bridge_off,
    ], env=env, cwd=work)
    command([
        "clang", "-std=c11", "-O3", "-D_DARWIN_C_SOURCE", "-Wall", "-Wextra",
        "-Werror", "-I", headers, "-c", bridge_source, "-o", bridge_obs,
    ], env=env, cwd=work)
    print("build HTTP server obs=off", file=sys.stderr, flush=True)
    command([
        kova, "build", server_source, "-O3", "-o", server_off,
        f"--link-lib={bridge_off}",
    ], env=env, cwd=work)
    print("build HTTP server obs=stub/live", file=sys.stderr, flush=True)
    command([
        kova, "build", server_source, "-O3", "-o", server_stub,
        f"--link-lib={bridge_obs}",
        f"--link-lib={obs_runtime_archive(kova)}",
    ], env=env, cwd=work)
    print("build HTTP load generator", file=sys.stderr, flush=True)
    if shutil.which("go", path=env.get("PATH")):
        command(["go", "build", "-trimpath", "-o", loadgen, loadgen_source],
                env=env, cwd=work)
    else:
        print("Go unavailable: using Python HTTP load generator", file=sys.stderr)
        loadgen = None
    return {
        "off": server_off,
        "stub_idle": server_stub,
        "live_obsd": server_stub,
        "loadgen": loadgen,
    }


def http_environment(base, *, profile, build_id="", token="", socket_path=""):
    env = {**base, "BENCH_HTTP_WORKERS": str(HTTP_CONNECTIONS)}
    if profile == "off":
        env.update(BENCH_OBS_ENABLE="", BENCH_OBS_SOCKET="")
    elif profile == "stub_idle":
        env.update(
            BENCH_OBS_ENABLE="1",
            BENCH_OBS_SOCKET="",
            BENCH_OBS_BUILD_ID=build_id,
            BENCH_OBS_TOKEN=token,
        )
    elif profile == "live_obsd":
        env.update(
            BENCH_OBS_ENABLE="1",
            BENCH_OBS_SOCKET=socket_path,
            BENCH_OBS_BUILD_ID=build_id,
            BENCH_OBS_TOKEN=token,
        )
    else:
        raise ValueError(f"unknown HTTP profile {profile}")
    return env


def read_ready_line(process, label, timeout=20):
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if not selector.select(timeout):
            raise ValueError(f"{label} did not announce readiness within {timeout}s")
        line = process.stdout.readline()
    if not line:
        code = process.poll()
        raise ValueError(f"{label} exited before readiness (status {code})")
    if isinstance(line, bytes):
        line = line.decode(errors="replace")
    return line.strip()


def stop_process(process, *, pidfile=None, timeout=5):
    if process.poll() is not None:
        return
    if pidfile is not None:
        try:
            os.kill(int(Path(pidfile).read_text()), signal.SIGTERM)
        except (OSError, ValueError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            process.terminate()
    try:
        process.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    if pidfile is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        try:
            process.kill()
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


class HttpServer:
    def __init__(self, process, port, pidfile, tracefile):
        self.process = process
        self.port = port
        self.pidfile = pidfile
        self.tracefile = tracefile
        self.peak_rss_bytes = 0


@contextmanager
def running_http_server(binary, env, tag):
    pidfile = Path(env["TMPDIR"]) / f"{tag}.pid"
    tracefile = Path(env["TMPDIR"]) / f"{tag}.time"
    pidfile.unlink(missing_ok=True)
    tracefile.unlink(missing_ok=True)
    shell = (
        'printf "%s\\n" "$$" > "$1"; shift; exec "$@"'
    )
    with tracefile.open("wb") as trace:
        process = subprocess.Popen(
            [
                str(DARWIN_TIME), "-l", "/bin/sh", "-c", shell,
                "bench-server", str(pidfile), str(binary),
            ],
            cwd=env["TMPDIR"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=trace,
            start_new_session=True,
        )
        handle = None
        try:
            line = read_ready_line(process, "HTTP server")
            fields = line.split()
            require(len(fields) == 2 and fields[0] == "ready",
                    f"invalid HTTP readiness line: {line!r}")
            try:
                port = int(fields[1])
            except ValueError as error:
                raise ValueError(f"invalid HTTP port in {line!r}") from error
            handle = HttpServer(process, port, pidfile, tracefile)
            yield handle
        finally:
            stop_process(process, pidfile=pidfile)
        if handle is not None:
            trace.flush()
            handle.peak_rss_bytes = rss_bytes(tracefile.read_bytes())


class WireFrame(NamedTuple):
    opcode: int
    flags: int
    request_id: int
    status: int
    payload: bytes


def encode_frame(opcode, payload=b"", *, flags=0, request_id=1, status=0):
    require(len(payload) <= 65536, "observability frame payload exceeds 64 KiB")
    header = OBS_HEADER.pack(
        OBS_MAGIC, OBS_VERSION, opcode, len(payload), flags, request_id,
        status, 0,
    )
    frame = bytearray(header + payload)
    struct.pack_into("<I", frame, 28, zlib.crc32(frame) & 0xFFFFFFFF)
    return bytes(frame)


def decode_frame(data):
    require(len(data) >= OBS_HEADER_BYTES, "short observability frame")
    magic, version, opcode, length, flags, request_id, status, crc = OBS_HEADER.unpack_from(data)
    require(magic == OBS_MAGIC and version == OBS_VERSION,
            "invalid observability frame magic or version")
    require(len(data) == OBS_HEADER_BYTES + length, "observability frame length mismatch")
    work = bytearray(data)
    struct.pack_into("<I", work, 28, 0)
    require(zlib.crc32(work) & 0xFFFFFFFF == crc, "observability frame CRC mismatch")
    return WireFrame(opcode, flags, request_id, status, bytes(data[OBS_HEADER_BYTES:]))


def recv_exact(sock, size):
    chunks = bytearray()
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            raise EOFError("observability peer closed the connection")
        chunks.extend(chunk)
    return bytes(chunks)


def recv_frame(sock):
    header = recv_exact(sock, OBS_HEADER_BYTES)
    magic, version, opcode, length, flags, request_id, status, crc = OBS_HEADER.unpack(header)
    require(magic == OBS_MAGIC and version == OBS_VERSION,
            "invalid observability reply magic or version")
    payload = recv_exact(sock, length)
    frame = bytearray(header + payload)
    struct.pack_into("<I", frame, 28, 0)
    require(zlib.crc32(frame) & 0xFFFFFFFF == crc, "observability reply CRC mismatch")
    return WireFrame(opcode, flags, request_id, status, payload)


def tls_request(port, context, data, *, timeout=5):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname="127.0.0.1") as secure:
            secure.sendall(data)
            return recv_frame(secure)


def openssl(openssl_path, env, *arguments):
    command([openssl_path, *arguments], env=env, timeout=60)


def generate_certificates(openssl_path, directory, env):
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    ca_key = directory / "ca.key"
    ca_pem = directory / "ca.pem"
    openssl(
        openssl_path, env,
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-sha256", "-subj", "/CN=B12-CA", "-keyout", ca_key, "-out", ca_pem,
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
    )
    server_extensions = directory / "server.ext"
    client_extensions = directory / "client.ext"
    server_extensions.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        "subjectKeyIdentifier=hash\n"
    )
    client_extensions.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature\n"
        "extendedKeyUsage=clientAuth\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        "subjectKeyIdentifier=hash\n"
    )
    for name, extensions in (("server", server_extensions), ("client", client_extensions)):
        key = directory / f"{name}.key"
        request = directory / f"{name}.csr"
        certificate = directory / f"{name}.pem"
        openssl(
            openssl_path, env,
            "req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-subj", f"/CN={name}", "-keyout", key, "-out", request,
        )
        openssl(
            openssl_path, env,
            "x509", "-req", "-in", request, "-CA", ca_pem, "-CAkey", ca_key,
            "-CAcreateserial", "-days", "1", "-sha256",
            "-extfile", extensions, "-out", certificate,
        )
    return {
        "ca": ca_pem,
        "server_cert": directory / "server.pem",
        "server_key": directory / "server.key",
        "client_cert": directory / "client.pem",
        "client_key": directory / "client.key",
    }


class Obsd(NamedTuple):
    process: subprocess.Popen
    port: int
    uds_dir: Path
    certs: dict
    context: ssl.SSLContext


@contextmanager
def running_obsd(obsd_path, openssl_path, work, env):
    certs = generate_certificates(
        openssl_path, work / "certs", env
    )
    uds_dir = work / "uds"
    uds_dir.mkdir(mode=0o700)
    os.chmod(uds_dir, 0o700)
    audit = work / "obsd-audit.jsonl"
    process = subprocess.Popen(
        [
            str(obsd_path),
            "--listen", "127.0.0.1:0",
            "--uds-dir", str(uds_dir),
            "--cert", str(certs["server_cert"]),
            "--key", str(certs["server_key"]),
            "--ca", str(certs["ca"]),
            "--audit-log", str(audit),
            "--max-instances", "8",
            "--max-tokens", "16384",
        ],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    try:
        line = read_ready_line(process, obsd_path.name)
        match = re.fullmatch(r"(?:kova|keel)-obsd listening on port ([0-9]+)", line)
        require(match, f"invalid {obsd_path.name} readiness line: {line!r}")
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(certs["ca"]))
        context.load_cert_chain(str(certs["client_cert"]), str(certs["client_key"]))
        handle = Obsd(process, int(match[1]), uds_dir, certs, context)
        yield handle
        require(process.poll() is None,
                f"keel-obsd exited during measurement with status {process.poll()}")
    finally:
        stop_process(process)


def cluster_overview(obsd, request_id):
    reply = tls_request(
        obsd.port,
        obsd.context,
        encode_frame(
            OBS_OP_OVERVIEW,
            struct.pack("<Q", 16384),
            flags=OBS_CLUSTER_OVERVIEW,
            request_id=request_id,
        ),
    )
    require(
        reply.status in (OBS_STATUS_OK, OBS_STATUS_PARTIAL),
        f"keel-obsd overview failed with status {reply.status}",
    )
    try:
        return json.loads(reply.payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("keel-obsd overview returned invalid JSON") from error


def routed_instance_request(obsd, instance, opcode, payload, request_id, *, timeout=5):
    encoded_name = instance.encode()
    require(encoded_name and len(encoded_name) <= 255,
            "invalid observability instance basename")
    routed = bytes([len(encoded_name)]) + encoded_name + payload
    reply = tls_request(
        obsd.port,
        obsd.context,
        encode_frame(
            opcode,
            routed,
            flags=OBS_INSTANCE_ROUTE,
            request_id=request_id,
        ),
        timeout=timeout,
    )
    require(reply.opcode == opcode and reply.request_id == request_id,
            "observability reply does not match its request")
    return reply


def routed_open_request(obsd, instance, payload, request_id):
    return routed_instance_request(
        obsd, instance, OBS_OP_OPEN_LEASE, payload, request_id
    )


def open_lease_payload(build_id, token):
    build = bytes.fromhex(build_id)
    secret = bytes.fromhex(token)
    require(len(build) == OBS_BUILD_BYTES and len(secret) == OBS_TOKEN_BYTES,
            "observability identities must be 32-byte hexadecimal values")
    plan = (
        OBS_INSTRUCTION.pack(OBS_PRED_CONST_I64, 0, 0, 0, 0, 1)
        + OBS_INSTRUCTION.pack(OBS_PRED_RET, 0, 0, 0, 0, 0)
    )
    prefix = (
        build + secret + secrets.token_bytes(16)
        + struct.pack("<QII", OBS_LEASE_TTL_NS, OBS_IO_COMPLETE_SITE, 2)
    )
    return build, secret, prefix + plan


def lease_from_reply(reply):
    require(reply.status == OBS_STATUS_OK and len(reply.payload) == 16,
            f"observability lease open failed with status {reply.status}")
    lease = struct.unpack_from("<Q", reply.payload, 0)[0]
    require(lease != 0, "observability lease ID is zero")
    return lease


def poll_ring(obsd, instance, build, token, lease, worker, request_id,
              limit=OBS_PAGE_MAX):
    payload = build + token + struct.pack("<QII", lease, worker, limit)
    reply = routed_instance_request(
        obsd, instance, OBS_OP_POLL_RING, payload, request_id, timeout=3
    )
    require(reply.status in (OBS_STATUS_OK, OBS_STATUS_PARTIAL),
            f"observability ring poll failed with status {reply.status}")
    require(len(reply.payload) >= 8, "short observability ring page")
    count, dropped = struct.unpack_from("<II", reply.payload, 0)
    require(count <= limit, "observability ring page exceeds its limit")
    require(len(reply.payload) == 8 + count * OBS_EVENT_BYTES,
            "observability ring page length mismatch")
    return reply.status, count, dropped


def close_lease(obsd, instance, build, token, lease, request_id):
    reply = routed_instance_request(
        obsd,
        instance,
        OBS_OP_CLOSE_LEASE,
        build + token + struct.pack("<Q", lease),
        request_id=request_id,
    )
    require(reply.status == OBS_STATUS_OK, f"observability lease close failed with status {reply.status}")


class RingPoller:
    def __init__(self, obsd, instance, build, token, lease, workers):
        self.obsd = obsd
        self.instance = instance
        self.build = build
        self.token = token
        self.lease = lease
        self.workers = workers
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="b12-ring-poller")
        self.lock = threading.Lock()
        self.records = 0
        self.pages = 0
        self.requests = 0
        self.dropped = 0
        self.request_id = 10_000
        self.error = None
        self.started = False

    def _next_request(self):
        with self.lock:
            self.request_id += 1
            return self.request_id

    def _record(self, count, dropped):
        with self.lock:
            self.pages += 1
            self.requests += 1
            self.records += count
            self.dropped = max(self.dropped, dropped)

    def _poll(self, worker):
        request_id = self._next_request()
        status, count, dropped = poll_ring(
            self.obsd, self.instance, self.build, self.token, self.lease,
            worker, request_id,
        )
        self._record(count, dropped)
        if dropped:
            raise ValueError(f"observability ring dropped {dropped} events on worker {worker}")
        return status, count

    def _sweep(self):
        for worker in range(self.workers):
            if self.stop.is_set():
                return
            self._poll(worker)

    def _run(self):
        try:
            while not self.stop.wait(0.005):
                self._sweep()
        except BaseException as error:
            self.error = error
            self.stop.set()

    def start(self):
        self.started = True
        try:
            self.thread.start()
        except BaseException:
            self.started = False
            raise

    def __enter__(self):
        self.start()
        return self

    def stop_and_join(self):
        self.stop.set()
        if not self.started:
            return
        self.thread.join(timeout=10)
        require(not self.thread.is_alive(), "observability ring poller did not stop")
        if self.error is not None:
            raise ValueError(f"observability ring poller failed: {self.error}") from self.error

    def finish(self):
        self.stop_and_join()
        for worker in range(self.workers):
            for _ in range(4096):
                status, count = self._poll(worker)
                if status == OBS_STATUS_OK and count == 0:
                    break
                require(status == OBS_STATUS_PARTIAL or count > 0,
                        f"observability ring stalled on worker {worker}")
            else:
                raise ValueError(f"observability ring did not drain worker {worker}")
        require(self.dropped == 0, f"observability ring dropped {self.dropped} events")
        return {
            "observed_events": self.records,
            "poll_pages": self.pages,
            "poll_requests": self.requests,
        }

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.stop_and_join()
        except BaseException as cleanup_error:
            if exc_type is None:
                raise
            print(
                f"warning: observability ring poller cleanup failed after "
                f"{exc_type.__name__}: {cleanup_error}",
                file=sys.stderr,
                flush=True,
            )
        return False


def validate_loadgen(data, requests):
    require(data.get("requests") == requests, f"load generator measured {data.get('requests')} requests")
    require(data.get("workers") == HTTP_CONNECTIONS,
            f"load generator used {data.get('workers')} connections")
    require(data.get("errors") == 0, f"load generator saw {data.get('errors')} HTTP errors")
    require(data.get("new_connections") == 0,
            f"keep-alive violated with {data.get('new_connections')} new measured connections")
    elapsed = data.get("elapsed_ns")
    require(isinstance(elapsed, int) and elapsed > 0, "invalid load generator duration")
    require(
        0 < data.get("p50_ns", 0) <= data.get("p99_ns", 0)
        <= data.get("p999_ns", 0) <= data.get("max_ns", 0),
        f"invalid HTTP latency summary: {data}",
    )
    return data


def run_loadgen(loadgen, port, requests, env):
    prefix = [loadgen] if loadgen else [sys.executable, SUITE_PATH / "obs_overhead/loadgen.py"]
    result = command([
        *prefix, "-port", port, "-workers", HTTP_CONNECTIONS,
        "-requests", requests, "-warmup", HTTP_WARMUP_PER_CONNECTION,
    ], env=env, timeout=120)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError(f"load generator returned invalid JSON: {result.stdout[:1000]!r}") from error
    return validate_loadgen(data, requests)


def wait_for_instance(obsd, basename, build_id, attempts=20):
    for attempt in range(1, attempts + 1):
        catalog = cluster_overview(obsd, 900 + attempt)
        instances = catalog.get("data", {}).get("instances", [])
        for instance in instances:
            if instance.get("instance_id") == basename:
                require(instance.get("status") == "ok",
                        f"keel-obsd discovery status for {basename}: {instance.get('status')}")
                require(instance.get("build_id") == build_id,
                        "keel-obsd discovered the wrong target build ID")
                return catalog
        time.sleep(0.025)
    raise ValueError(f"keel-obsd did not discover {basename}")


def http_sample(profile, round_index, data, requests, server_rss):
    elapsed_ns = data["elapsed_ns"]
    return {
        "profile": profile,
        "round": round_index + 1,
        "requests": requests,
        "workers": HTTP_CONNECTIONS,
        "qps": requests * 1e9 / elapsed_ns,
        "elapsed_ns": elapsed_ns,
        "elapsed_ms": elapsed_ns / 1e6,
        "p50_ns": data["p50_ns"],
        "p99_ns": data["p99_ns"],
        "p999_ns": data["p999_ns"],
        "max_ns": data["max_ns"],
        "errors": data["errors"],
        "new_connections": data["new_connections"],
        "server_peak_rss_bytes": server_rss,
    }


def measure_http_row(profile, binaries, base_env, obsd, requests, tag):
    build_id = secrets.token_hex(OBS_BUILD_BYTES)
    token = secrets.token_hex(OBS_TOKEN_BYTES)
    socket_path = obsd.uds_dir / "b12-target.sock" if obsd is not None else None
    if socket_path is not None:
        socket_path.unlink(missing_ok=True)
    env = http_environment(
        base_env,
        profile=profile,
        build_id=build_id,
        token=token,
        socket_path=str(socket_path) if socket_path is not None else "",
    )
    control_mode = "disabled" if profile == "off" else "stub_inactive"
    observed_events = 0
    poll_requests = 0
    with running_http_server(binaries[profile], env, tag) as server:
        build = bytes.fromhex(build_id)
        secret = bytes.fromhex(token)
        lease = None
        if profile == "live_obsd":
            require(obsd is not None and socket_path is not None,
                    "live observability requires keel-obsd")
            build, secret, open_payload = open_lease_payload(build_id, token)
            try:
                wait_for_instance(obsd, socket_path.name, build_id)
                reply = routed_open_request(
                    obsd, socket_path.name, open_payload, request_id=501
                )
                lease = lease_from_reply(reply)
                control_mode = "mtls"
            except Exception as error:
                raise ValueError(
                    f"live observability mTLS control failed: {error}"
                ) from error

        poller = None
        try:
            if lease is not None:
                poller = RingPoller(
                    obsd, socket_path.name, build, secret, lease,
                    HTTP_CONNECTIONS,
                )
                poller.start()
            data = run_loadgen(binaries["loadgen"], server.port, requests, env)
            require(server.process.poll() is None, "HTTP server exited during measurement")
            if poller is not None:
                poller_data = poller.finish()
                observed_events = poller_data["observed_events"]
                poll_requests = poller_data["poll_requests"]
                expected_events = requests + 1 + HTTP_CONNECTIONS * HTTP_WARMUP_PER_CONNECTION
                require(
                    observed_events == expected_events,
                    f"live collector observed {observed_events} events, "
                    f"expected {expected_events}",
                )
        finally:
            active = sys.exc_info()
            cleanup_errors = []
            try:
                if poller is not None:
                    poller.__exit__(*active)
            except BaseException as error:
                cleanup_errors.append(error)
            try:
                if lease is not None:
                    close_lease(
                        obsd, socket_path.name, build, secret, lease,
                        request_id=504,
                    )
            except BaseException as error:
                cleanup_errors.append(error)
            if cleanup_errors:
                if active[1] is None:
                    raise cleanup_errors[0]
                for error in cleanup_errors:
                    print(
                        f"warning: live observability cleanup failed after "
                        f"{active[0].__name__}: {error}",
                        file=sys.stderr,
                        flush=True,
                    )
        require(server.process.poll() is None, "HTTP server exited during measurement")
    sample = http_sample(profile, 0, data, requests, server.peak_rss_bytes)
    sample.update(
        observed_events=observed_events,
        poll_requests=poll_requests,
        control_mode=control_mode,
    )
    return sample


def measure_http_workload(binaries, base_env, obsd, requests, rounds, warmup):
    samples = []
    live_offset = 0
    for round_index in range(-warmup, rounds):
        tag = "warmup" if round_index < 0 else f"round {round_index + 1}"
        for profile in rotated(HTTP_PROFILES, max(round_index, 0)):
            print(f"http {profile} {tag}", file=sys.stderr, flush=True)
            sample = measure_http_row(
                profile, binaries, base_env, obsd, requests,
                f"http-{profile}-{live_offset}",
            )
            print(
                f"  {profile}: {sample['qps']:,.0f} qps, "
                f"p50={sample['p50_ns'] / 1e3:.1f}us, "
                f"rss={sample['server_peak_rss_bytes'] / 1024**2:.2f}MiB",
                file=sys.stderr,
                flush=True,
            )
            live_offset += 1
            if round_index < 0:
                continue
            sample["round"] = round_index + 1
            samples.append(sample)
    return samples


def aggregate_error_samples(samples, calls, selected_profiles=ERROR_PROFILES):
    rates = {}
    for rate in ERROR_RATES:
        ok, errors = expected_counts(calls, rate)
        checksum = expected_checksum(calls, rate)
        profiles = {}
        for profile in selected_profiles:
            rows = sorted(
                (row for row in samples if row["rate"] == rate and row["profile"] == profile),
                key=lambda row: row["round"],
            )
            require(rows, f"no measured error rows for rate={rate}% {profile}")
            metrics = {
                key: metric_stats(rows, key)
                for key in ("elapsed_ns", "wall_ns", "ns_per_call", "wall_ms", "peak_rss_bytes")
            }
            profiles[profile] = {
                "verification": {
                    "calls": calls,
                    "rate": rate,
                    "ok": ok,
                    "err": errors,
                    "checksum": checksum,
                    "matched": True,
                },
                "metrics": metrics,
            }
        rates[str(rate)] = profiles
    return rates


def aggregate_http_samples(samples):
    profiles = {}
    for profile in HTTP_PROFILES:
        rows = sorted(
            (row for row in samples if row["profile"] == profile),
            key=lambda row: row["round"],
        )
        require(rows, f"no measured HTTP rows for {profile}")
        metrics = {key: metric_stats(rows, key) for key in HTTP_METRICS}
        profiles[profile] = {
            "metrics": metrics,
            "control_modes": sorted({row["control_mode"] for row in rows}),
            "errors": sum(row["errors"] for row in rows),
            "new_connections": sum(row["new_connections"] for row in rows),
        }
    return profiles


def compute_http_deltas(profiles):
    baseline = profiles["off"]["metrics"]
    deltas = {}
    for profile in HTTP_PROFILES:
        row = {}
        for metric in DELTA_METRICS:
            base = baseline[metric]["median"]
            measured = profiles[profile]["metrics"][metric]["median"]
            row[metric] = {
                "off_median": base,
                "profile_median": measured,
                "delta_pct": percent_delta(measured, base),
            }
        deltas[profile] = row
    return deltas


def collect_provenance(kova, obsd_path, rounds, warmup, smoke, suite_hash):
    git_head = value("git", "-C", ROOT, "rev-parse", "HEAD")
    git_dirty = bool(value(
        "git", "-C", ROOT, "status", "--porcelain", "--untracked-files=normal"
    ))
    cpu = probe_value(("sysctl", "-n", "machdep.cpu.brand_string"),
                      fallback=platform.processor() or "unknown")
    try:
        logical_cpus = int(value("sysctl", "-n", "hw.logicalcpu"))
    except (ValueError, OSError):
        logical_cpus = os.cpu_count() or 1
    try:
        memory_bytes = int(value("sysctl", "-n", "hw.memsize"))
    except (ValueError, OSError):
        memory_bytes = 0
    return {
        "git_head_sha": git_head,
        "git_dirty": git_dirty,
        "kova_sha256": sha256(kova),
        "libkeel_rt_sha256": sha256(runtime_archive(kova)),
        "platform": platform.platform(),
        "cpu": cpu,
        "logical_cpus": logical_cpus,
        "memory_bytes": memory_bytes,
        "rounds": rounds,
        "warmup": warmup,
        "smoke": smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "toolchains": {
            "kova": probe_value((kova, "--version"), fallback="version unavailable"),
            "go": probe_value(("go", "version")),
            "http_load_generator": "go" if shutil.which("go") else "python asyncio",
            "rustc": probe_value(("rustc", "--version")),
            "clang": value("clang", "--version").splitlines()[0],
            "clang++": probe_value(("clang++", "--version")).splitlines()[0],
            "openssl": probe_value(("openssl", "version")),
            "keel_obsd_sha256": sha256(obsd_path) if obsd_path is not None else None,
            "python": platform.python_version(),
        },
        "suite_sha256": suite_hash,
        "load_average_start": list(os.getloadavg()),
    }


def report_markdown(report, json_sha256):
    provenance = report["provenance"]
    configuration = report["configuration"]
    error_metrics = report["metrics"]["error_hot_path"]
    http_metrics = report["metrics"]["observability"]
    deltas = report["deltas_vs_obs_off"]
    mib = 1024 ** 2
    lines = [
        "# Keel B12 · error hot-path and observability overhead",
        "",
        f"{provenance['cpu']} · {provenance['logical_cpus']} logical CPUs · "
        f"{provenance['memory_bytes'] // 1024**3} GiB RAM · {provenance['platform']}",
        "",
        (
            "Smoke mode: one reduced measured round after one warmup round."
            if configuration["smoke"]
            else f"{configuration['warmup_rounds']} warmup and "
                 f"{configuration['measured_rounds']} measured rounds per row. "
                 "Tables show medians."
        ),
        "",
        "Positive percentage deltas mean the profile is larger than `obs=off`; "
        "for QPS this means faster, while for latency and RSS this means overhead. "
        "Deltas are computed as `(profile - off) / off * 100` without rounding in JSON.",
        "",
        "## Provenance",
        "",
        "```json",
        json.dumps(provenance, indent=2),
        "```",
        "",
        f"Report JSON SHA-256 `{json_sha256}`",
        "",
        "## Workload A · Error hot path",
        "",
        (
            f"Three-level `root -> middle -> leaf` propagation over "
            f"{configuration['error_calls']:,} calls per run. `leaf` fails when "
            "`index % 100 < rate`; successes contribute `index * 3 + 7`, failures "
            "contribute `1`. Every profile is checked against the same independent "
            "closed-form ok/error counts and checksum before its timing is accepted."
        ),
        "",
    ]

    def table(title, columns):
        lines.extend([
            f"### {title}",
            "",
            "| " + " | ".join(columns) + " |",
            "| " + " | ".join(["---", *["---:"] * (len(columns) - 1)]) + " |",
        ])

    def row(*columns):
        lines.append("| " + " | ".join(str(item) for item in columns) + " |")

    for rate in ERROR_RATES:
        table(
            f"{rate}% errors",
            ["Profile", "ns/call", "Wall ms", "Peak RSS MiB", "ok", "err", "checksum", "× Keel"],
        )
        keel_rows = error_metrics[str(rate)]["keel-o3"]["metrics"]
        keel_ns = keel_rows["ns_per_call"]["median"]
        for profile in configuration["error_profiles"]:
            measured = error_metrics[str(rate)][profile]
            metrics = measured["metrics"]
            verification = measured["verification"]
            ratio = metrics["ns_per_call"]["median"] / keel_ns
            row(
                ERROR_LABELS[profile],
                f"{metrics['ns_per_call']['median']:.3f}",
                f"{metrics['wall_ms']['median']:.3f}",
                f"{metrics['peak_rss_bytes']['median'] / mib:.2f}",
                verification["ok"],
                verification["err"],
                verification["checksum"],
                f"{ratio:.2f}×",
            )
        lines.append("")

    lines.extend([
        "## Workload B · Live HTTP observability",
        "",
        (
            f"Identical keep-alive order server, {configuration['http_connections']} "
            f"connections, {configuration['http_requests']:,} measured requests, and "
            f"{configuration['http_warmup_requests_per_connection']} warmup requests "
            "per connection. `stub_idle` initializes `rt_obs_stub` and executes the "
            "event call without a lease. `live_obsd` runs `keel-obsd`, discovers the "
            "target over mTLS, opens an active `KEEL_OBS_IO_COMPLETE` lease through "
            "the daemon, and polls and drains the ring through that same route while "
            "the load runs."
        ),
        "",
    ])
    table(
        "Profiles",
        [
            "Profile", "QPS", "QPS Δ", "P50 µs", "P50 Δ", "P99 µs", "P99 Δ",
            "P99.9 µs", "P99.9 Δ", "Server RSS MiB", "RSS Δ", "Errors", "New conns",
        ],
    )
    for profile in HTTP_PROFILES:
        metrics = http_metrics[profile]["metrics"]
        delta = deltas[profile]
        row(
            HTTP_LABELS[profile],
            f"{metrics['qps']['median']:,.0f}",
            f"{delta['qps']['delta_pct']:+.2f}%",
            f"{metrics['p50_ns']['median'] / 1e3:.2f}",
            f"{delta['p50_ns']['delta_pct']:+.2f}%",
            f"{metrics['p99_ns']['median'] / 1e3:.2f}",
            f"{delta['p99_ns']['delta_pct']:+.2f}%",
            f"{metrics['p999_ns']['median'] / 1e3:.2f}",
            f"{delta['p999_ns']['delta_pct']:+.2f}%",
            f"{metrics['server_peak_rss_bytes']['median'] / mib:.2f}",
            f"{delta['server_peak_rss_bytes']['delta_pct']:+.2f}%",
            http_metrics[profile]["errors"],
            http_metrics[profile]["new_connections"],
        )
    lines.append("")
    live = http_metrics["live_obsd"]
    control_modes = ", ".join(live["control_modes"])
    lines.extend([
        f"Live collector control path: `{control_modes}`. "
        f"Median observed events per round: "
        f"{float(live['metrics']['observed_events']['median']):,.0f}; "
        f"median ring poll requests: "
        f"{float(live['metrics']['poll_requests']['median']):,.0f}.",
        "",
        "## Verification",
        "",
    ])
    for rate in ERROR_RATES:
        verification = report["verification"]["error_chain"]["rates"][str(rate)]
        lines.append(
            f"- {rate}%: all five profiles produced `ok={verification['ok']}`, "
            f"`err={verification['err']}`, `checksum={verification['checksum']}`."
        )
    lines.extend([
        (
            f"- HTTP: every measured round had 0 errors and 0 new measured "
            f"connections across {configuration['http_requests']:,} requests per row."
        ),
        (
            f"- Live collection: every round drained exactly "
            f"{report['verification']['http']['live_expected_events']:,} events "
            "(measured requests + preflight + per-connection warmup)."
        ),
        "",
        "## Reproduce",
        "",
        "```sh",
        "python3 benchmarks/b12_err_obs_overhead/run.py \\",
        "  --kova /path/to/kova --smoke --out-dir /tmp/bench-smoke-b12",
        "python3 benchmarks/b12_err_obs_overhead/run.py \\",
        "  --kova /path/to/kova --out-dir /tmp/bench-b12",
        "```",
    ])
    return "\n".join(lines)


@contextmanager
def report_lock(directory, mode):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def restore_previous(destination, backup):
    if backup.exists():
        if destination.exists():
            try:
                if os.path.samestat(destination.stat(), backup.stat()):
                    return
            except OSError:
                pass
        os.replace(backup, destination)
    else:
        destination.unlink(missing_ok=True)


def publish_reports(report, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    json_data = (
        json.dumps(report, indent=2, allow_nan=False) + "\n"
    ).encode()
    markdown = report_markdown(report, hashlib.sha256(json_data).hexdigest())
    json_path = directory / "results.json"
    md_path = directory / "results.md"
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".b12-"
    ) as staging:
        staged_json = Path(staging) / "results.json"
        staged_md = Path(staging) / "results.md"
        for path, data in ((staged_json, json_data), (staged_md, markdown.encode())):
            with path.open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        backups = (
            (json_path, Path(staging) / "previous.json"),
            (md_path, Path(staging) / "previous.md"),
        )
        for destination, backup in backups:
            if destination.exists():
                os.link(destination, backup)
        try:
            staged_json.replace(json_path)
            staged_md.replace(md_path)
        except BaseException:
            rollback_errors = []
            for destination, backup in reversed(backups):
                try:
                    restore_previous(destination, backup)
                except BaseException as error:
                    rollback_errors.append(error)
            for error in rollback_errors:
                print(
                    f"warning: could not restore previous report: {error}",
                    file=sys.stderr,
                    flush=True,
                )
            raise
    return markdown


def verify_sync(directory):
    directory = Path(directory)
    with report_lock(directory, fcntl.LOCK_SH):
        json_data = (directory / "results.json").read_bytes()
        markdown_bytes = (directory / "results.md").read_bytes()
    try:
        markdown = markdown_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("results.md is not valid UTF-8") from error
    report = json.loads(json_data)
    require(isinstance(report, dict), "invalid JSON report")
    require(report.get("schema_version") == "1.0", "unexpected results schema")
    require(report.get("suite") == SUITE, "results belong to a different suite")
    provenance = report.get("provenance")
    require(isinstance(provenance, dict), "results lack provenance metadata")
    missing = REQUIRED_PROVENANCE - provenance.keys()
    require(not missing, f"results provenance lacks {', '.join(sorted(missing))}")
    require(isinstance(report.get("metrics"), dict), "results lack structured metrics")
    require(isinstance(report.get("verification"), dict), "results lack verification data")
    match = PROVENANCE_PATTERN.search(markdown)
    require(match, "reports lack shared provenance metadata")
    try:
        markdown_provenance = json.loads(match[1])
    except json.JSONDecodeError as error:
        raise ValueError("invalid Markdown provenance JSON") from error
    require(markdown_provenance == provenance, "reports disagree on provenance")
    require(match[2] == hashlib.sha256(json_data).hexdigest(),
            "reports come from different measurement runs")
    expected = report_markdown(
        report, hashlib.sha256(json_data).hexdigest()
    ).encode("utf-8")
    require(markdown_bytes == expected,
            "results.md is not the deterministic rendering of results.json")


def make_report(meta, configuration, error_samples, http_samples):
    error_metrics = aggregate_error_samples(error_samples, configuration["error_calls"], configuration["error_profiles"])
    http_profiles = aggregate_http_samples(http_samples)
    deltas = compute_http_deltas(http_profiles)
    verification_rates = {}
    calls = configuration["error_calls"]
    for rate in ERROR_RATES:
        ok, errors = expected_counts(calls, rate)
        rate_rows = [
            sample for sample in error_samples if sample["rate"] == rate
        ]
        require(rate_rows, f"no measured rows for error rate {rate}")
        signatures = {
            (sample["ok"], sample["err"], sample["checksum"])
            for sample in rate_rows
        }
        require(
            len(signatures) == 1,
            f"cross-language parity failed at rate {rate}: {sorted(signatures)}",
        )
        require(
            all(
                (sample["ok"], sample["err"], sample["checksum"])
                == (ok, errors, expected_checksum(calls, rate))
                for sample in rate_rows
            ),
            f"error parity failed at rate {rate}",
        )
        verification_rates[str(rate)] = {
            "calls": calls,
            "rate": rate,
            "ok": ok,
            "err": errors,
            "checksum": expected_checksum(calls, rate),
            "profiles": list(configuration["error_profiles"]),
        }
    live_expected = (
        configuration["http_requests"] + 1
        + configuration["http_connections"] * HTTP_WARMUP_PER_CONNECTION
    )
    live_rows = [row for row in http_samples if row["profile"] == "live_obsd"]
    require(live_rows, "no measured live observability rows")
    require(
        all(row["observed_events"] == live_expected for row in live_rows),
        "live collector did not observe every expected HTTP event",
    )
    require(
        all(row["errors"] == 0 and row["new_connections"] == 0
            for row in http_samples),
        "HTTP verification failed",
    )
    meta = dict(meta)
    meta["load_average_end"] = list(os.getloadavg())
    return {
        "schema_version": "1.0",
        "suite": SUITE,
        "provenance": meta,
        "configuration": configuration,
        "metrics": {
            "error_hot_path": error_metrics,
            "observability": http_profiles,
        },
        "deltas_vs_obs_off": deltas,
        "verification": {
            "error_chain": {
                "formula": (
                    "fail = index % 100 < rate; success checksum = index * 3 + 7; "
                    "error checksum = 1"
                ),
                "rates": verification_rates,
            },
            "http": {
                "requests_per_round": configuration["http_requests"],
                "connections": HTTP_CONNECTIONS,
                "warmup_requests_per_connection": HTTP_WARMUP_PER_CONNECTION,
                "errors": 0,
                "new_connections": 0,
                "live_expected_events": live_expected,
            },
        },
    }


def configuration_for(args):
    rounds = 1 if args.smoke else args.rounds
    warmup = 1
    return {
        "measured_rounds": rounds,
        "warmup_rounds": warmup,
        "smoke": bool(args.smoke),
        "error_calls": SMOKE_ERROR_CALLS if args.smoke else FULL_ERROR_CALLS,
        "error_rates": list(ERROR_RATES),
        "error_profiles": list(ERROR_PROFILES),
        "http_requests": SMOKE_HTTP_REQUESTS if args.smoke else FULL_HTTP_REQUESTS,
        "http_connections": HTTP_CONNECTIONS,
        "http_profiles": list(HTTP_PROFILES),
        "http_warmup_requests_per_connection": HTTP_WARMUP_PER_CONNECTION,
    }


def run_benchmark(args, kova):
    configuration = configuration_for(args)
    obsd_path = executable(adjacent_artifact(kova, ("kova-obsd", "keel-obsd")), "kova-obsd")
    openssl_path = shutil.which("openssl")
    require(openssl_path, "openssl is required for ephemeral mTLS certificates")
    require(DARWIN_TIME.is_file(), "Darwin /usr/bin/time is required for Peak RSS")
    require(platform.system() == "Darwin" and platform.machine() == "arm64",
            "B12 requires native macOS arm64")

    initial_suite_hash = suite_digest()
    meta = collect_provenance(
        kova,
        obsd_path,
        configuration["measured_rounds"],
        configuration["warmup_rounds"],
        configuration["smoke"],
        initial_suite_hash,
    )
    kova_hash = sha256(kova)
    runtime_hash = sha256(runtime_archive(kova))
    print(json.dumps(meta, indent=2), file=sys.stderr, flush=True)

    with tempfile.TemporaryDirectory(prefix="b12-", dir="/tmp") as temporary:
        work = Path(temporary)
        env = environment(work)
        error_binaries = build_error_programs(kova, work, env)
        configuration["error_profiles"] = list(error_binaries)
        error_samples = measure_error_workload(
            error_binaries,
            configuration["error_calls"],
            configuration["measured_rounds"],
            configuration["warmup_rounds"],
            env,
        )
        headers = runtime_headers(kova)
        http_binaries = build_http_programs(kova, work, env, headers)
        with running_obsd(obsd_path, openssl_path, work, env) as obsd:
            http_samples = measure_http_workload(
                http_binaries,
                env,
                obsd,
                configuration["http_requests"],
                configuration["measured_rounds"],
                configuration["warmup_rounds"],
            )

        require(sha256(kova) == kova_hash, "kova changed during benchmarking")
        require(sha256(runtime_archive(kova)) == runtime_hash,
                "libkeel_rt.a changed during benchmarking")
        require(suite_digest() == initial_suite_hash,
                "benchmark sources changed during benchmarking")
        require(value("git", "-C", ROOT, "rev-parse", "HEAD")
                == meta["git_head_sha"], "HEAD changed during benchmarking")
        report = make_report(meta, configuration, error_samples, http_samples)
        markdown = publish_reports(report, args.out_dir)
    print(markdown)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--kova",
        type=Path,
        help="path to kova (default: auto-detect build/kova)",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=3,
        help="measured rounds per full row (default: 3; smoke always uses 1)",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--smoke",
        action="store_true",
        help="one reduced round: 200,000 error calls and 2,000 HTTP requests",
    )
    modes.add_argument(
        "--verify-sync",
        action="store_true",
        help="verify existing results.json and results.md without running",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=SUITE_PATH,
        help="directory for results.json and results.md (default: suite folder)",
    )
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify_sync:
            verify_sync(args.out_dir)
            print("Benchmark JSON and Markdown are in sync.")
            return 0
        kova = executable(args.kova, "kova") if args.kova else default_kova()
        run_benchmark(args, kova)
    except (ValueError, subprocess.SubprocessError, OSError, ssl.SSLError) as error:
        print(f"benchmark failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
