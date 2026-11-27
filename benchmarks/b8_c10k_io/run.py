#!/usr/bin/env python3
"""Build, measure, and verify native macOS arm64 C10K benchmarks."""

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
import resource
import selectors
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile

SUITE = Path(__file__).resolve().parent
ROOT = SUITE.parents[1]
PROFILES = {"keel-o3": "keel", "go": "go", "rust-release": "rs", "clang-o3": "c"}
WIDTHS = (1000, 5000, 10000)
SMOKE_WIDTHS = (128, 512)
REQUESTS_PER_ACTIVE = 48
WARMUP = 1
FD_TARGET = 32768
FD_RESERVE = 64
SPAWN_WORKERS = 4
DARWIN_TIME = "/usr/bin/time"
HTTP_MEASURES = (
    "server_peak_rss_bytes", "rss_kib_per_connection", "qps", "active_qps",
    "p50_us", "p99_us", "p999_us", "max_us", "heartbeats", "missed_heartbeat_ticks",
)
SPAWN_MEASURES = ("wall_ms", "peak_rss_bytes")


def positive_rounds(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("rounds must be positive")
    return count


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to a prebuilt native keelc")
    parser.add_argument("--rounds", type=positive_rounds, default=3)
    parser.add_argument("--smoke", action="store_true", help="run one measured round at reduced widths")
    parser.add_argument("--verify-sync", action="store_true", help="verify the existing JSON and Markdown pair")
    parser.add_argument("--out-dir", type=Path, default=SUITE)
    args = parser.parse_args(argv)
    if args.smoke:
        args.rounds = 1
    return args


def require(condition, message):
    if not condition:
        raise ValueError(message)


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def command(args, *, cwd=None, env=None, timeout=120):
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, text=True, errors="replace",
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            kill_group(proc)
            proc.communicate()
            raise
    require(proc.returncode == 0,
            f"{args[0]} exited {proc.returncode}\n{stdout[-2000:]}{stderr[-4000:]}")
    return stdout, stderr


def value(*args, **kwargs):
    return command(args, **kwargs)[0].strip()


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def compiler_artifacts(explicit):
    candidates = [explicit] if explicit is not None else [
        ROOT / "build/keelc",
        ROOT / "build/macos-arm64-release/keelc",
        Path("/Users/jihuayu/code/keel/build/keelc"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            compiler = candidate.resolve()
            for runtime in (compiler.parent.parent / "lib/libkeel_rt.a", compiler.parent / "libkeel_rt.a"):
                if runtime.is_file():
                    return compiler, runtime
    raise ValueError("a prebuilt keelc and libkeel_rt.a are required (set --keelc to select a compiler)")


def descriptor_budget():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    kernel_max = int(value("sysctl", "-n", "kern.maxfilesperproc"))
    target = min(FD_TARGET, hard, kernel_max)
    note = ""
    if soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (OSError, ValueError) as exc:
            note = f" ({exc})"
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    effective = min(soft, kernel_max)
    if effective < FD_TARGET:
        print(f"RLIMIT_NOFILE usable soft limit is {effective} of requested {FD_TARGET}{note}", file=sys.stderr)
    return {
        "requested_soft": FD_TARGET,
        "soft": soft,
        "hard": None if hard == resource.RLIM_INFINITY else hard,
        "kernel_max_per_process": kernel_max,
        "fd_reserve_per_process": FD_RESERVE,
        "max_supported_connections": max(0, effective - FD_RESERVE),
    }


def environment(work, cores):
    return {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(work),
        "GOCACHE": str(work / "go-cache"),
        "GOMODCACHE": str(work / "go-mod-cache"),
        "GOPATH": str(work / "go-path"),
        "GOENV": "off",
        "GOTOOLCHAIN": "local",
        "GO111MODULE": "off",
        "GOWORK": "off",
        "GOOS": "darwin",
        "GOARCH": "arm64",
        "GOFLAGS": "",
        "CGO_ENABLED": "0",
        "GOGC": "100",
        "GOMEMLIMIT": "off",
        "GOMAXPROCS": str(cores),
        "GODEBUG": "",
    }


def provenance(args, compiler, runtime, cores, work, env):
    # Older compilers identify themselves through the binary digest.
    keel_version = subprocess.run(
        [compiler, "--version"], cwd=work, env=env, capture_output=True, text=True, timeout=10,
    )
    head = value("git", "-C", ROOT, "rev-parse", "HEAD")
    return {
        "git_head_sha": head,
        "git_dirty": bool(value("git", "-C", ROOT, "status", "--porcelain")),
        "keelc_sha256": sha256(compiler),
        "libkeel_rt_sha256": sha256(runtime),
        "stdlib_tree_sha": value("git", "-C", ROOT, "rev-parse", f"{head}:std"),
        "platform": platform.platform(),
        "cpu": value("sysctl", "-n", "machdep.cpu.brand_string"),
        "logical_cpus": cores,
        "memory_bytes": int(value("sysctl", "-n", "hw.memsize")),
        "rounds": args.rounds,
        "warmup": WARMUP,
        "smoke": args.smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "load_average_start": list(os.getloadavg()),
        "toolchains": {
            "keelc": {
                "path": str(compiler), "runtime_archive": str(runtime),
                "version": keel_version.stdout.strip() if keel_version.returncode == 0 else None,
            },
            "go": value("go", "version", cwd=work, env=env),
            "rustc": value("rustc", "-vV", cwd=work, env=env),
            "clang": value("clang", "--version", cwd=work, env=env),
            "macos_build": value("sw_vers", "-buildVersion"),
        },
    }


def build(work, env, compiler, head):
    archive = work / "stdlib.tar"
    command(["git", "-C", ROOT, "archive", "-o", archive, head, "std"], cwd=work, env=env)
    command(["/usr/bin/tar", "-xf", archive], cwd=work, env=env)
    loadgen = work / "loadgen"
    command(["go", "build", "-trimpath", "-o", loadgen, SUITE / "loadgen.go"], cwd=work, env=env)

    binaries = {}
    for profile, extension in PROFILES.items():
        print(f"build {profile}", file=sys.stderr, flush=True)
        for workload in ("server", "spawn"):
            output = work / f"{profile}-{workload}"
            if profile == "keel-o3":
                stage = work / workload
                stage.mkdir()
                source = stage / f"{workload}.keel"
                shutil.copyfile(SUITE / "keel" / source.name, source)
                args = [compiler, "build", source, "-O3", "-o", output]
            elif profile == "go":
                args = ["go", "build", "-trimpath", "-o", output, SUITE / f"go/{workload}.{extension}"]
            elif profile == "rust-release":
                args = [
                    "rustc", "--edition=2024", "-C", "opt-level=3", "-C", "debug-assertions=no",
                    SUITE / f"rust/{workload}.{extension}", "-o", output,
                ]
            else:
                args = [
                    "clang", "-std=c17", "-D_DARWIN_C_SOURCE", "-O3", "-Wall", "-Wextra", "-Werror",
                    "-pthread", SUITE / f"c/{workload}.{extension}", "-o", output,
                ]
            command(args, cwd=work, env=env)
            binaries[profile, workload] = output
    return binaries, loadgen


def rss_bytes(stderr):
    match = re.search(r"^\s*(\d+)\s+maximum resident set size$", stderr, re.MULTILINE)
    require(match and int(match[1]) > 0, f"missing Darwin time(1) peak RSS\n{stderr[-4000:]}")
    return int(match[1])


def stop_server(timer, pidfile):
    if timer.poll() is not None:
        return
    try:
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        timer.wait(timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        kill_group(timer)
        timer.wait()


def http_checksum(active):
    # Each active connection traverses all eight seeds six times.
    checksum_cycle = sum((seed * 6789 + 17) % 1000003 for seed in range(12345, 12353))
    return active * (REQUESTS_PER_ACTIVE // 8) * checksum_cycle


def measure_connections(binary, loadgen, width, work, env):
    pidfile, trace = work / "server.pid", work / "server.time"
    pidfile.unlink(missing_ok=True)
    # The shell writes its PID then execs the server. time(1) only accounts
    # for that child. The client runs in a separate process group.
    cmd = [
        DARWIN_TIME, "-l", "/bin/sh", "-c",
        'printf "%s\\n" "$$" > "$1"; shift; exec "$@"', "b8-server", pidfile, binary,
    ]
    with trace.open("w", encoding="utf-8") as stderr, subprocess.Popen(
        cmd, cwd=work, env=env, stdout=subprocess.PIPE, stderr=stderr,
        start_new_session=True, text=True,
    ) as timer:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(timer.stdout, selectors.EVENT_READ)
                require(ready.select(timeout=15), "server readiness timed out")
                line = timer.stdout.readline()
            match = re.fullmatch(r"ready (\d+)\n", line)
            require(match and 1 <= int(match[1]) <= 65535, f"invalid server readiness {line!r}")
            output, _ = command([
                loadgen, "-port", match[1], "-connections", str(width),
                "-requests-per-active", str(REQUESTS_PER_ACTIVE),
            ], cwd=work, env=env)
            require(timer.poll() is None, "server exited during the load")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            stop_server(timer, pidfile)
            raise ValueError(f"{exc}\n{trace.read_text(errors='replace')[-4000:]}") from exc
        finally:
            stop_server(timer, pidfile)
    require(timer.returncode == -signal.SIGTERM, f"unexpected server exit {timer.returncode}")

    active = (width + 4) // 5
    idle = width - active
    result = json.loads(output)
    require(result["errors"] == 0 and result["connections"] == width
            and result["active_connections"] == active and result["idle_connections"] == idle
            and result["requests"] == active * REQUESTS_PER_ACTIVE and result["heartbeats"] >= idle
            and result["response_checksum"] == http_checksum(active),
            f"HTTP connection, response or checksum verification failed: {result}")
    require(result["elapsed_ns"] > 0
            and 0 < result["active_qps"] <= result["qps"]
            and 5000 <= result["p50_us"] <= result["p99_us"] <= result["p999_us"] <= result["max_us"],
            f"invalid HTTP timing: {result}")
    rss = rss_bytes(trace.read_text(errors="replace"))
    result.update(server_peak_rss_bytes=rss, rss_kib_per_connection=rss / (1024 * width))
    return result


def measure_spawn(binary, tasks, work, env):
    stdout, stderr = command(
        [DARWIN_TIME, "-l", binary], cwd=work, env={
            **env, "B8_TASKS": str(tasks), "GOMAXPROCS": str(SPAWN_WORKERS),
        }, timeout=45,
    )
    match = re.fullmatch(r"spawn (\d+) (\d+) (\d+)\n", stdout)
    require(match, f"invalid spawn output: {stdout!r}")
    elapsed, count, checksum = map(int, match.groups())
    expected = sum((i * i * 17 + i * 31 + 7) % 1000003 for i in range(tasks))
    require(elapsed > 0 and count == tasks and checksum == expected,
            f"spawn count or checksum mismatch: {stdout.strip()!r}")
    return {"tasks": count, "checksum": checksum, "wall_ms": elapsed / 1e6,
            "peak_rss_bytes": rss_bytes(stderr)}


def summarize(rows, names):
    columns = {name: [row[name] for row in rows] for name in names}
    return {
        **{
            label: {name: aggregate(values) for name, values in columns.items()}
            for label, aggregate in (("median", statistics.median), ("min", min), ("max", max))
        },
        "rounds": rows,
    }


def measure_rounds(rounds, widths, tasks, binaries, loadgen, work, env):
    profiles = list(PROFILES)
    network = {profile: {str(width): [] for width in widths} for profile in profiles}
    spawn = {profile: [] for profile in profiles}
    for index in range(-WARMUP, rounds):
        offset = max(0, index) % len(profiles)
        order = profiles[offset:] + profiles[:offset]
        label = "warmup" if index < 0 else f"round {index + 1}/{rounds}"
        for width in widths:
            for profile in order:
                print(f"A {width} {profile} {label}", file=sys.stderr, flush=True)
                row = measure_connections(binaries[profile, "server"], loadgen, width, work, env)
                if index >= 0:
                    network[profile][str(width)].append(row)
        for profile in order:
            print(f"B {tasks} {profile} {label}", file=sys.stderr, flush=True)
            row = measure_spawn(binaries[profile, "spawn"], tasks, work, env)
            if index >= 0:
                spawn[profile].append(row)
    return {
        "connections": {profile: {width: summarize(rows, HTTP_MEASURES) for width, rows in series.items()}
                        for profile, series in network.items()},
        "spawn": {profile: summarize(rows, SPAWN_MEASURES) for profile, rows in spawn.items()},
    }


def render_markdown(report, digest):
    config = report["configuration"]
    meta = report["provenance"]
    network = report["metrics"]["connections"]
    spawn = report["metrics"]["spawn"]
    lines = [
        "# B8 C10K I/O and task spawn",
        "",
        f"Median of {meta['rounds']} measured round(s) after {meta['warmup']} warmup round(s).",
        "",
        "## Persistent HTTP/1.1 connections",
        "",
        "| Profile | Connections | Peak RSS (bytes) | KiB/connection | Total QPS | Delayed QPS | P50 (µs) | P99 (µs) | P99.9 (µs) | Max (µs) | Missed HB ticks | Errors | Checksum |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for width in config["measured_connection_counts"]:
        for profile in network:
            data = network[profile][str(width)]
            m = data["median"]
            first = data["rounds"][0]
            lines.append(
                f"| {profile} | {width:,} | {m['server_peak_rss_bytes']:,.0f} | "
                f"{m['rss_kib_per_connection']:,.2f} | {m['qps']:,.1f} | {m['active_qps']:,.1f} | "
                f"{m['p50_us']:,.1f} | {m['p99_us']:,.1f} | {m['p999_us']:,.1f} | {m['max_us']:,.1f} | "
                f"{m['missed_heartbeat_ticks']:,.1f} | {first['errors']} | {first['response_checksum']} |"
            )
    if config["skipped_connection_counts"]:
        skipped = ", ".join(map(str, config["skipped_connection_counts"]))
        maximum = config["nofile"]["max_supported_connections"]
        lines.extend(["", f"Skipped widths {skipped} because the per-process fd budget supports at most {maximum} connections."])
    lines.extend([
        "",
        "## Task spawn, barrier and teardown",
        "",
        "| Profile | Tasks | Wall (ms) | Peak RSS (bytes) | Sum |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for profile, data in spawn.items():
        m, first = data["median"], data["rounds"][0]
        lines.append(
            f"| {profile} | {first['tasks']:,} | {m['wall_ms']:.3f} | "
            f"{m['peak_rss_bytes']:,.0f} | {first['checksum']} |"
        )
    lines.extend([
        "", "## Provenance", "", "```json", json.dumps(meta, indent=2), "```", "",
        f"Report JSON SHA-256 `{digest}`", "",
    ])
    return "\n".join(lines)


@contextmanager
def report_lock(directory, mode):
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def publish_reports(report, directory):
    json_data = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    markdown = render_markdown(report, hashlib.sha256(json_data).hexdigest()).encode()
    directory.mkdir(parents=True, exist_ok=True)
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".b8-report-",
    ) as temp:
        stage = Path(temp)
        for name, data in (("results.json", json_data), ("results.md", markdown)):
            with (stage / name).open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        json_path = directory / "results.json"
        backup = stage / "previous.json"
        if json_path.exists():
            os.link(json_path, backup)
        os.replace(stage / json_path.name, json_path)
        try:
            os.replace(stage / "results.md", directory / "results.md")
        except OSError:
            if backup.exists():
                os.replace(backup, json_path)
            else:
                json_path.unlink()
            raise


def verify_sync(directory):
    with report_lock(directory, fcntl.LOCK_SH):
        data = (directory / "results.json").read_bytes()
        markdown = (directory / "results.md").read_bytes()
    report = json.loads(data)
    require(isinstance(report, dict) and report.get("schema_version") == "1.0"
            and report.get("suite") == SUITE.name, "invalid B8 report schema")
    digest = hashlib.sha256(data).hexdigest()
    require(f"Report JSON SHA-256 `{digest}`".encode() in markdown.splitlines(),
            "results.json SHA-256 does not match results.md")
    require(markdown == render_markdown(report, digest).encode(), "results.md differs from the rendered JSON")


def run(args):
    require(platform.system() == "Darwin" and platform.machine() == "arm64",
            "measurements require native macOS arm64")
    compiler, runtime = compiler_artifacts(args.keelc)
    nofile = descriptor_budget()
    requested = SMOKE_WIDTHS if args.smoke else WIDTHS
    widths = [width for width in requested if width <= nofile["max_supported_connections"]]
    skipped = [width for width in requested if width not in widths]
    if skipped:
        print(f"Skipping widths {skipped} with fd budget for {nofile['max_supported_connections']} connections",
              file=sys.stderr)
    require(widths, "the current fd budget cannot support any requested width")
    tasks = 1000 if args.smoke else 10000
    cores = os.cpu_count() or 1
    with tempfile.TemporaryDirectory(prefix="b8-c10k-") as temp:
        work = Path(temp)
        env = environment(work, cores)
        meta = provenance(args, compiler, runtime, cores, work, env)
        binaries, loadgen = build(work, env, compiler, meta["git_head_sha"])
        metrics = measure_rounds(args.rounds, widths, tasks, binaries, loadgen, work, env)
    report = {
        "schema_version": "1.0", "suite": SUITE.name,
        "provenance": meta,
        "configuration": {
            "requested_connection_counts": requested,
            "measured_connection_counts": widths,
            "skipped_connection_counts": skipped,
            "requests_per_active_connection": REQUESTS_PER_ACTIVE,
            "heartbeat_period_ms": 100,
            "upstream_delay_ms": 5,
            "spawn_tasks": tasks,
            "spawn_workers": SPAWN_WORKERS,
            "nofile": nofile,
        },
        "metrics": metrics,
    }
    publish_reports(report, args.out_dir)


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify_sync:
            verify_sync(args.out_dir)
            print(f"Reports in {args.out_dir} are in sync")
        else:
            run(args)
            print(f"Verified all measured rounds and wrote reports to {args.out_dir}")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"{SUITE.name}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
