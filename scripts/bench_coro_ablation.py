#!/usr/bin/env python3
"""Sweep Keel coroutine profiles on the native B3 HTTP keep-alive server."""

import argparse
from array import array
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "benchmarks/cross_lang"
SERVER_SOURCES = (
    SUITE / "b3_http_api/native.keel",
    SUITE / "b3_http_api/api.keel",
    SUITE / "order/order.keel",
)
RUNTIME_FLAGS = {
    "KEEL_CORO_MODE", "KEEL_STACK_RECLAIM_WATERMARK",
    "KEEL_CORO_FREEZE", "KEEL_STACK_SLAB", "KEEL_CORO_SLAB_STACKS",
}
PROFILES = {
    "default": ("auto", {}),
    "stackful": ("stackful", {}),
    "tier2": ("stackful", {}),
    "tier3": ("stackful", {"KEEL_CORO_FREEZE": "1"}),
    "slab": ("stackful", {"KEEL_STACK_SLAB": "1", "KEEL_CORO_SLAB_STACKS": "1"}),
}
ORDER = b'{"id":100000,"sku":"sku-0","qty":10,"unit":10000}'
REQUEST = (b"POST /orders HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n"
           b"Content-Type: application/json\r\nContent-Length: " + str(len(ORDER)).encode() +
           b"\r\n\r\n" + ORDER)
EXPECTED = b'{"id":100000,"sku":"sku-0","total":100000}'
IO_ERRORS = (OSError, ValueError, asyncio.TimeoutError)
CONNECT_BATCH_LIMIT = 64


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return value


def connection_counts(text):
    try:
        counts = tuple(positive_int(part) for part in text.split(","))
    except (ValueError, argparse.ArgumentTypeError):
        raise argparse.ArgumentTypeError("expected comma-separated positive connection counts") from None
    if len(counts) != len(set(counts)):
        raise argparse.ArgumentTypeError("connection counts must be distinct")
    return counts


def matrix(args):
    rows = []
    for conns in args.conns:
        for profile, (mode, overrides) in PROFILES.items():
            env = dict(overrides)
            if profile == "tier2":
                env["KEEL_STACK_RECLAIM_WATERMARK"] = str(args.reclaim_watermark)
            rows.append({"profile": profile, "connections": conns, "coro_mode": mode, "runtime_env": env})
    return rows


def git(*args):
    return subprocess.check_output(["git", "-C", ROOT, *args], text=True).strip()


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def find_keelc(explicit):
    candidates = [explicit] if explicit else [
        os.environ.get("KEELC"), ROOT / "build/macos-arm64-release/keelc",
        ROOT / "build/keelc", "keelc",
    ]
    for candidate in candidates:
        if candidate and (path := shutil.which(candidate)):
            return Path(path).resolve()
    raise ValueError("build keelc or point --keelc at an executable compiler")


def build_servers(keelc, work, env, workers):
    for source in SERVER_SOURCES:
        shutil.copyfile(source, work / source.name)
    (work / "std").symlink_to(ROOT / "std", target_is_directory=True)
    # The B3 worker count sets runtime carriers. Hold it fixed as socket density rises.
    env["BENCH_HTTP_WORKERS"] = str(workers)
    binaries = {}
    for mode in dict.fromkeys(mode for mode, _ in PROFILES.values()):
        binary = work / ("server-" + mode)
        subprocess.run(
            [keelc, "build", work / "native.keel", "-O3", f"--coro-mode={mode}", "-o", binary],
            cwd=work, env=env, check=True, timeout=180, stdout=sys.stderr,
        )
        binaries[mode] = binary
    return binaries


async def exchange(sock):
    loop = asyncio.get_running_loop()
    started = time.perf_counter_ns()
    await loop.sock_sendall(sock, REQUEST)
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = await loop.sock_recv(sock, 1024)
        if not chunk:
            raise ValueError("connection closed before HTTP headers")
        data.extend(chunk)
        if len(data) > 4096:
            raise ValueError("oversized HTTP response")
    header, body = data.split(b"\r\n\r\n", 1)
    status, *lines = bytes(header).split(b"\r\n")
    fields = {name.lower(): value.strip() for name, value in (line.split(b":", 1) for line in lines)}
    if (status.split()[:2] != [b"HTTP/1.1", b"201"] or
        fields.get(b"content-length") != str(len(EXPECTED)).encode() or
        fields.get(b"content-type") != b"application/json" or
        fields.get(b"connection", b"").lower() == b"close"):
        raise ValueError(f"unexpected HTTP response {status!r}")
    while len(body) < len(EXPECTED):
        chunk = await loop.sock_recv(sock, len(EXPECTED) - len(body))
        if not chunk:
            raise ValueError("connection closed before HTTP body")
        body.extend(chunk)
    if body != EXPECTED:
        raise ValueError("HTTP response body does not match the order")
    return time.perf_counter_ns() - started


def linux_source_span():
    """Use loopback aliases before the client exhausts one ephemeral port range."""
    if platform.system() != "Linux":
        return None
    low, high = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    return max(1, (high - low + 1) // 4)


async def open_and_warm(index, port, source_span, timeout):
    sock = socket.socket()
    try:
        sock.setblocking(False)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if source_span:
            address = 0x7F000001 + index // source_span
            if address >= 0x7FFFFFFF:
                raise ValueError("Linux loopback alias range exhausted")
            sock.bind((socket.inet_ntoa(address.to_bytes(4, "big")), 0))
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port)), timeout)
        await asyncio.wait_for(exchange(sock), timeout)
        return sock
    except BaseException:
        sock.close()
        raise


def memory_snapshot(pid):
    if platform.system() == "Linux":
        proc = Path("/proc") / str(pid)
        with (proc / "maps").open("rb") as mappings:
            vmas = sum(1 for _ in mappings)
        try:
            source, key = "smaps_rollup", "Rss:"
            memory = (proc / source).read_text()
        except OSError:
            source, key = "status", "VmRSS:"
            memory = (proc / source).read_text()
        rss = next((int(line.split()[1]) for line in memory.splitlines() if line.startswith(key)), None)
        if rss is None:
            raise ValueError(f"could not read {key} from /proc/{pid}/{source}")
        return rss * 1024, vmas, f"/proc/<pid>/{source}"
    rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True, timeout=5)
    return int(rss.strip()) * 1024, None, "ps rss"


def record_error(row, error):
    row["errors"] += 1
    if row["first_error"] is None:
        row["first_error"] = f"{type(error).__name__}: {error}".rstrip(": ")


def latency_summary(samples):
    if not samples:
        return dict.fromkeys(("p50_ns", "p99_ns", "p999_ns"))
    ordered = sorted(samples)
    return {key: ordered[(len(ordered) * rank + 999) // 1000 - 1]
            for key, rank in (("p50_ns", 500), ("p99_ns", 990), ("p999_ns", 999))}


async def measure_connections(args, row, port, server, source_offset):
    sockets = []
    latencies = array("Q")
    try:
        source_span = linux_source_span()
        # Bound connection bursts below the default listener backlog.
        connect_batch = min(args.in_flight, CONNECT_BATCH_LIMIT)
        for base in range(0, row["connections"], connect_batch):
            batch = await asyncio.gather(*(
                open_and_warm(source_offset + index, port, source_span, args.timeout)
                for index in range(base, min(base + connect_batch, row["connections"]))
            ), return_exceptions=True)
            for connection in batch:
                if isinstance(connection, IO_ERRORS):
                    record_error(row, connection)
                elif isinstance(connection, BaseException):
                    raise connection
                else:
                    sockets.append(connection)
            row["connections_ready"] = len(sockets)
            if row["errors"]:
                return
        # Give the last handler time to return from its warmup into the idle wait.
        await asyncio.sleep(0.2)
        row["rss_bytes"], row["vma_count"], row["rss_source"] = memory_snapshot(server.pid)
        started = time.perf_counter_ns()
        for base in range(0, len(sockets), args.in_flight):
            active = sockets[base:base + args.in_flight]
            for _ in range(args.requests_per_conn):
                row["attempted_ops"] += len(active)
                responses = await asyncio.gather(*(
                    asyncio.wait_for(exchange(sock), args.timeout) for sock in active
                ), return_exceptions=True)
                healthy = []
                for sock, response in zip(active, responses):
                    if isinstance(response, IO_ERRORS):
                        record_error(row, response)
                    elif isinstance(response, BaseException):
                        raise response
                    else:
                        latencies.append(response)
                        healthy.append(sock)
                active = healthy
            if server.poll() is not None:
                break
        row["elapsed_ns"] = time.perf_counter_ns() - started
        row["completed_ops"] = len(latencies)
        row["qps"] = len(latencies) * 1e9 / row["elapsed_ns"]
        row.update(latency_summary(latencies))
    finally:
        for sock in sockets:
            sock.close()


def ensure_descriptors(connections):
    needed = connections + 128  # sockets plus listener, runtime, and client control descriptors
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft == resource.RLIM_INFINITY or soft >= needed:
        return
    if hard != resource.RLIM_INFINITY and hard < needed:
        raise ValueError(f"RLIMIT_NOFILE hard limit {hard} is below the required {needed}")
    resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))


def run_case(args, case, binary, work, env, source_offset):
    row = {
        **case, "connections_ready": 0, "planned_ops": case["connections"] * args.requests_per_conn,
        "attempted_ops": 0, "completed_ops": 0, "errors": 0, "first_error": None,
        **dict.fromkeys(("server_stderr", "rss_bytes", "rss_source", "vma_count", "elapsed_ns",
                         "qps", "p50_ns", "p99_ns", "p999_ns")),
    }
    try:
        ensure_descriptors(case["connections"])
        with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            [binary], cwd=work, env={**env, **case["runtime_env"]}, stdout=subprocess.PIPE, stderr=stderr,
        ) as server:
            try:
                with selectors.DefaultSelector() as ready:
                    ready.register(server.stdout, selectors.EVENT_READ)
                    if not ready.select(timeout=args.timeout):
                        raise ValueError("server did not announce a port")
                    message = server.stdout.readline().decode().split()
                if len(message) != 2 or message[0] != "ready" or not 1 <= (port := int(message[1])) <= 65535:
                    raise ValueError(f"invalid server readiness message {message!r}")
                asyncio.run(measure_connections(args, row, port, server, source_offset))
                if server.poll() is not None:
                    raise ValueError(f"server exited with status {server.returncode}")
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                stderr.seek(0)
                row["server_stderr"] = stderr.read(4096).decode(errors="replace").strip() or None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        record_error(row, error)
    return row


def provenance(keelc):
    return {
        "git_head_sha": git("rev-parse", "HEAD"),
        "git_dirty": bool(git("status", "--porcelain")),
        "stdlib_tree_sha": git("rev-parse", "HEAD:std"),
        "keelc": str(keelc),
        "keelc_sha256": digest(keelc),
        "os": platform.system(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "cpu_count": os.cpu_count(),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


def markdown(report):
    title = "# Coroutine connection-density ablation"
    lines = [title, "", report["workload"], ""]
    settings = {key: report[key] for key in (
        "dry_run", "workers", "connect_batch_size", "in_flight", "requests_per_conn", "timeout_seconds",
    )}
    lines.extend(["```json", json.dumps({**settings, **report.get("provenance", {})}, indent=2), "```", ""])
    if report["dry_run"]:
        lines.extend(["| Connections | Profile | Compiler coroutine mode | Runtime overrides |",
                      "| ---: | --- | --- | --- |"])
        for case in report["matrix"]:
            env = ", ".join(f"`{key}={value}`" for key, value in case["runtime_env"].items()) or "—"
            lines.append(f"| {case['connections']} | {case['profile']} | {case['coro_mode']} | {env} |")
    else:
        lines.extend(f"- `{case['profile']}` uses `--coro-mode={case['coro_mode']}`" +
                     "".join(f" and `{key}={value}`" for key, value in case["runtime_env"].items())
                     for case in report["matrix"][:len(PROFILES)])
        lines.append("")
        lines.extend(["RSS is the server's resident process memory after warmup with connections parked. "
                      "Linux VMA counts come from `/proc/<pid>/maps`. QPS divides successful client "
                      "exchanges by the measurement wall time. Latencies use nearest rank.", "",
                      "| Profile | Ready / target | RSS MiB | VMAs | QPS | Completed / planned | P50 µs | P99 µs | P99.9 µs | Errors |",
                      "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
        def pretty(value, scale=None):
            if value is None:
                return "—"
            return str(value) if scale is None else f"{value / scale:,.2f}"

        for row in report["results"]:
            cells = [row["profile"], f"{row['connections_ready']} / {row['connections']}",
                     pretty(row["rss_bytes"], 1024**2), pretty(row["vma_count"]), pretty(row["qps"], 1),
                     f"{row['completed_ops']} / {row['planned_ops']}",
                     *(pretty(row[key], 1000) for key in ("p50_ns", "p99_ns", "p999_ns")), str(row["errors"])]
            lines.append("| " + " | ".join(cells) + " |")
        for row in report["results"]:
            if row["first_error"]:
                error = " ".join(row["first_error"].splitlines())
                lines.extend(["", f"- {row['profile']} at {row['connections']} connections reported {error}"])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "On Linux, large sweeps require enough file descriptors, VMAs and RAM for both endpoints. "
        "The driver spreads its source ports across loopback addresses."
    ))
    parser.add_argument("--conns", type=connection_counts, default=(32, 64, 256, 1024),
                        help="comma-separated open connection counts (default: 32,64,256,1024)")
    parser.add_argument("--workers", type=positive_int, default=4, help="fixed server carrier count (default: 4)")
    parser.add_argument("--in-flight", type=positive_int, default=256, help="client batch size (default: 256)")
    parser.add_argument("--requests-per-conn", type=positive_int, default=8, help="measured requests on each connection (default: 8)")
    parser.add_argument("--timeout", type=positive_int, default=10, help="seconds allowed per connection or exchange (default: 10)")
    parser.add_argument("--reclaim-watermark", type=int, default=8, help="Tier 2 stack pool reclaim watermark (default: 8)")
    parser.add_argument("--keelc", help="compiler path (also reads KEELC or searches local builds and PATH)")
    parser.add_argument("--dry-run", action="store_true", help="print the matrix without building or opening sockets")
    parser.add_argument("--json", type=Path, help="write a JSON report")
    parser.add_argument("--md", type=Path, help="write a Markdown report")
    args = parser.parse_args(argv)
    if not 0 <= args.reclaim_watermark < 2 * sys.maxsize + 1:
        parser.error("--reclaim-watermark must fit in the runtime's size_t and be non-negative")
    if args.json and args.md and args.json.resolve() == args.md.resolve():
        parser.error("--json and --md need distinct paths")

    report = {
        "schema_version": 1,
        "dry_run": args.dry_run,
        "workload": "Persistent loopback B3 HTTP/1.1 with the Tier 1 readiness-gated server. "
                    "The default profile enables Tier 4 lowering at -O3. Native TCP/HTTP waits "
                    "use its stackful fallback at this revision.",
        "workers": args.workers,
        "requests_per_conn": args.requests_per_conn,
        "in_flight": args.in_flight,
        "connect_batch_size": min(args.in_flight, CONNECT_BATCH_LIMIT),
        "timeout_seconds": args.timeout,
        "matrix": matrix(args),
        "results": [],
    }
    try:
        if not args.dry_run:
            keelc = find_keelc(args.keelc)
            report["provenance"] = provenance(keelc)
            with tempfile.TemporaryDirectory(prefix="keel-coro-ablation-") as tmp:
                work = Path(tmp)
                env = {key: value for key, value in os.environ.items() if key not in RUNTIME_FLAGS}
                env.update(LC_ALL="C", TMPDIR=tmp, KEEL_GLOBAL_CACHE_DIR=str(work / "cas"),
                           KEEL_LOCAL_CACHE_DIR=str(work / "cache"))
                binaries = build_servers(keelc, work, env, args.workers)
                # Keep indexing Linux aliases across cases so sockets in TIME_WAIT
                # from earlier profiles cannot exhaust the same source ports.
                source_offset = 0
                for case in report["matrix"]:
                    print(f"{case['profile']} · {case['connections']} connections", file=sys.stderr, flush=True)
                    report["results"].append(run_case(
                        args, case, binaries[case["coro_mode"]], work, env, source_offset,
                    ))
                    source_offset += case["connections"]
            if digest(keelc) != report["provenance"]["keelc_sha256"] or git("rev-parse", "HEAD") != report["provenance"]["git_head_sha"]:
                raise ValueError("compiler or HEAD changed during the sweep")
        json_text = json.dumps(report, indent=2, allow_nan=False) + "\n"
        md_text = markdown(report)
        if args.json:
            args.json.write_text(json_text, encoding="utf-8")
        if args.md:
            args.md.write_text(md_text, encoding="utf-8")
        if args.dry_run or not (args.json or args.md):
            print(json_text if args.dry_run else md_text, end="")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ablation failed: {error}", file=sys.stderr)
        return 1
    return int(any(row["errors"] for row in report["results"]))


if __name__ == "__main__":
    sys.exit(main())
