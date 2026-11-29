#!/usr/bin/env python3
"""Build, measure, and verify native macOS and Linux C10K benchmarks."""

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
TIME_COMMANDS = {
    "Darwin": ("/usr/bin/time", "-l"),
    "Linux": ("/usr/bin/time", "-f", "b8_peak_rss_kib %M"),
}
GO_ARCHITECTURES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64"}
HTTP_MEASURES = (
    "server_peak_rss_bytes", "rss_kib_per_connection", "qps", "active_qps",
    "p50_us", "p99_us", "p999_us", "max_us", "heartbeats", "missed_heartbeat_ticks",
)
SPAWN_MEASURES = ("wall_ms", "peak_rss_bytes")
FILE_MEASURES = ("wall_ms", "reads_per_second", "mib_per_second")
FILE_BACKENDS = {"Darwin": ("kqueue",), "Linux": ("epoll", "io_uring")}
FILE_BLOCK_BYTES = 4096
FILE_BLOCKS = 256
FILE_BATCH_DEPTH = 16
FILE_READS = 16_384
SMOKE_FILE_READS = 1_024
ACTIVE_PROCESS_GROUPS = {}
TERMINATION_REQUESTED = False
SPAWN_SCHEDULING = {
    "keel-o3": "{tasks:,} fibers / 4-worker TaskMgr; caller reduction",
    "go": "{tasks:,} goroutines / GOMAXPROCS=4; caller reduction",
    "rust-release": "{tasks:,} queued tasks / 4 threads; caller reduction",
    "clang-o3": "{tasks:,} queued tasks / 4 threads; caller reduction",
}


def positive_rounds(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("rounds must be positive")
    return count


def io_backend_mode(value):
    backends = value.split(",")
    if value != "auto" and (len(set(backends)) != len(backends)
                            or any(backend not in ("kqueue", "epoll", "io_uring") for backend in backends)):
        raise argparse.ArgumentTypeError("use auto or a comma-separated list of kqueue, epoll, io_uring")
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to a prebuilt native keelc")
    parser.add_argument("--rounds", type=positive_rounds, default=3)
    parser.add_argument("--smoke", action="store_true", help="run one measured round at reduced widths")
    parser.add_argument(
        "--io-backends", type=io_backend_mode, default="auto",
        help="Keel file I/O backends: auto (native defaults) or a comma-separated list",
    )
    parser.add_argument("--verify-sync", action="store_true", help="verify the existing JSON and Markdown pair")
    parser.add_argument("--out-dir", type=Path, default=SUITE)
    args = parser.parse_args(argv)
    if args.smoke:
        args.rounds = 1
    return args


def require(condition, message):
    if not condition:
        raise ValueError(message)


def kill_group(proc, sig=signal.SIGKILL):
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def restore_sigmask(mask):
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def spawn_process(args, **kwargs):
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        proc = subprocess.Popen(
            args, start_new_session=True, preexec_fn=lambda: restore_sigmask(previous), **kwargs,
        )
        ACTIVE_PROCESS_GROUPS[proc.pid] = proc
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return proc


def unregister_process(proc):
    ACTIVE_PROCESS_GROUPS.pop(proc.pid, None)


def terminate_process_group(proc, timeout=3):
    if proc.poll() is None:
        kill_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc, signal.SIGKILL)
            proc.wait()
    kill_group(proc, signal.SIGKILL)
    unregister_process(proc)


def terminate_process_groups():
    for proc in list(ACTIVE_PROCESS_GROUPS.values()):
        try:
            terminate_process_group(proc)
        except OSError:
            unregister_process(proc)


def handle_sigterm(signum, _frame):
    global TERMINATION_REQUESTED
    if TERMINATION_REQUESTED:
        return
    TERMINATION_REQUESTED = True
    raise SystemExit(128 + signum)


def command(args, *, cwd=None, env=None, timeout=120):
    proc = spawn_process(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, errors="replace",
    )
    try:
        with proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except BaseException:
                terminate_process_group(proc)
                proc.communicate()
                raise
    finally:
        unregister_process(proc)
    require(proc.returncode == 0,
            f"{args[0]} exited {proc.returncode}\n{stdout[-2000:]}{stderr[-4000:]}")
    return stdout, stderr


def value(*args, **kwargs):
    return command(args, **kwargs)[0].strip()


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def tree_sha256(directory):
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*"), key=lambda item: item.relative_to(directory).as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix().encode()
        data = path.read_bytes()
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def compiler_artifacts(explicit):
    candidates = [explicit] if explicit is not None else [
        ROOT / "build/keelc",
        ROOT / "build/macos-arm64-release/keelc",
        ROOT / "build/linux-x64-release/keelc",
        Path("/Users/jihuayu/code/keel/build/keelc"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            compiler = candidate.resolve()
            for runtime in (compiler.parent.parent / "lib/libkeel_rt.a", compiler.parent / "libkeel_rt.a"):
                if runtime.is_file():
                    compact = next((
                        archive for archive in (
                            compiler.parent.parent / "lib/libkeel_rt_compact.a",
                            compiler.parent / "libkeel_rt_compact.a",
                        ) if archive.is_file()
                    ), None)
                    return compiler, runtime.resolve(), compact.resolve() if compact else None
    raise ValueError("a prebuilt keelc and libkeel_rt.a are required (set --keelc to select a compiler)")


def isolate_toolchain(work, compiler, runtime, compact):
    root = work / "toolchain"
    binary = root / "bin/keelc"
    runtime_copy = root / "lib" / runtime.name
    compact_copy = root / "lib" / compact.name if compact else None
    binary.parent.mkdir(parents=True)
    runtime_copy.parent.mkdir(parents=True)
    shutil.copy2(compiler, binary)
    shutil.copy2(runtime, runtime_copy)
    if compact:
        shutil.copy2(compact, compact_copy)
    return root, binary, runtime_copy, compact_copy


def extract_stdlib(work, env, head, toolchain):
    archive = work / "stdlib.tar"
    command(["git", "-C", ROOT, "archive", "-o", archive, head, "std"], cwd=work, env=env)
    command(["/usr/bin/tar", "-xf", archive, "-C", toolchain], cwd=work, env=env)
    require((toolchain / "std").is_dir(), f"{head}:std did not extract into the isolated toolchain")


def descriptor_budget(system=None):
    system = system or platform.system()
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if system == "Darwin":
        kernel_max = int(value("sysctl", "-n", "kern.maxfilesperproc"))
    else:
        kernel_max = int(Path("/proc/sys/fs/nr_open").read_text())
    target = min(FD_TARGET, kernel_max, kernel_max if hard == resource.RLIM_INFINITY else hard)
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


def environment(work, cores, system):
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
        "GOOS": system.lower(),
        "GOARCH": GO_ARCHITECTURES[platform.machine()],
        "GOFLAGS": "",
        "CGO_ENABLED": "0",
        "GOGC": "100",
        "GOMEMLIMIT": "off",
        "GOMAXPROCS": str(cores),
        "GODEBUG": "",
        "KEEL_BENCH_BUILD": "",
        "KEEL_CRASH_OUT": "",
        "KEEL_IO_URING": "0",
    }


def provenance(args, source_compiler, source_runtime, source_compact, compiler, runtime, compact,
               toolchain, cores, work, env, system):
    # Older compilers identify themselves through the binary digest.
    keel_version = subprocess.run(
        [compiler, "--version"], cwd=work, env=env, capture_output=True, text=True, timeout=10,
    )
    head = value("git", "-C", ROOT, "rev-parse", "HEAD")
    repo_stdlib_tree = value("git", "-C", ROOT, "rev-parse", f"{head}:std")
    stdlib = toolchain / "std"
    installed_stdlib = source_compiler.parent.parent / "std"
    if system == "Darwin":
        cpu = value("sysctl", "-n", "machdep.cpu.brand_string")
        memory = int(value("sysctl", "-n", "hw.memsize"))
        host_build = {"macos_build": value("sw_vers", "-buildVersion")}
    else:
        # Linux aarch64 need not expose a model name.
        cpu = next((line.split(":", 1)[1].strip()
                    for line in Path("/proc/cpuinfo").read_text().splitlines()
                    if line.startswith("model name")), platform.machine())
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        host_build = {"linux_kernel": platform.release()}
    return {
        "git_head_sha": head,
        "git_dirty": bool(value("git", "-C", ROOT, "status", "--porcelain")),
        "keelc_sha256": sha256(compiler),
        "libkeel_rt_sha256": sha256(runtime),
        "libkeel_rt_compact_sha256": sha256(compact) if compact else None,
        "stdlib": {
            "resolved_path": str(stdlib),
            "tree_sha256": tree_sha256(stdlib),
            "git_tree_sha1": repo_stdlib_tree,
            "source": f"git archive {head}:std",
            "compiler_install_path": str(installed_stdlib) if installed_stdlib.is_dir() else None,
            "compiler_install_tree_sha256": (
                tree_sha256(installed_stdlib) if installed_stdlib.is_dir() else None
            ),
        },
        "platform": platform.platform(),
        "cpu": cpu,
        "logical_cpus": cores,
        "memory_bytes": memory,
        "rounds": args.rounds,
        "warmup": WARMUP,
        "smoke": args.smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "load_average_start": list(os.getloadavg()),
        "toolchains": {
            "keelc": {
                "path": str(source_compiler),
                "executed_path": str(compiler),
                "runtime_archive": str(source_runtime),
                "executed_runtime_archive": str(runtime),
                "compact_runtime_archive": str(source_compact) if source_compact else None,
                "executed_compact_runtime_archive": str(compact) if compact else None,
                "version": keel_version.stdout.strip() if keel_version.returncode == 0 else None,
            },
            "go": value("go", "version", cwd=work, env=env),
            "rustc": value("rustc", "-vV", cwd=work, env=env),
            "clang": value("clang", "--version", cwd=work, env=env),
            **host_build,
        },
    }


def build(work, env, compiler, system):
    loadgen = work / "loadgen"
    command(["go", "build", "-trimpath", "-o", loadgen, SUITE / "loadgen.go"], cwd=work, env=env)

    binaries = {}
    for profile, extension in PROFILES.items():
        print(f"build {profile}", file=sys.stderr, flush=True)
        workloads = ("server", "spawn")
        if system == "Linux" and profile in ("rust-release", "clang-o3"):
            workloads = ("spawn",)
        for workload in workloads:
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
                    "clang", "-std=c17", "-O3", "-Wall", "-Wextra", "-Werror",
                    "-pthread", SUITE / f"c/{workload}.{extension}", "-o", output,
                ]
                if system == "Darwin":
                    args.insert(2, "-D_DARWIN_C_SOURCE")
            command(args, cwd=work, env=env)
            binaries[profile, workload] = output
    return binaries, loadgen


def rss_bytes(stderr, system):
    if system == "Darwin":
        match = re.search(r"^\s*(\d+)\s+maximum resident set size$", stderr, re.MULTILINE)
        scale = 1
    else:
        match = re.search(r"^b8_peak_rss_kib (\d+)$", stderr, re.MULTILINE)
        scale = 1024
    require(match and int(match[1]) > 0, f"missing {system} time(1) peak RSS\n{stderr[-4000:]}")
    return int(match[1]) * scale


def stop_server(timer, pidfile):
    try:
        if timer.poll() is not None:
            return
        os.kill(int(pidfile.read_text()), signal.SIGTERM)
        timer.wait(timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        kill_group(timer)
        timer.wait()
    except BaseException:
        terminate_process_group(timer)
        raise


def http_checksum(active):
    # Each active connection traverses all eight seeds six times.
    checksum_cycle = sum((seed * 6789 + 17) % 1000003 for seed in range(12345, 12353))
    return active * (REQUESTS_PER_ACTIVE // 8) * checksum_cycle


def measure_connections(binary, loadgen, width, work, env, system):
    pidfile, trace = work / "server.pid", work / "server.time"
    pidfile.unlink(missing_ok=True)
    # The shell writes its PID then execs the server. time(1) only accounts
    # for that child. The client runs in a separate process group.
    cmd = [
        *TIME_COMMANDS[system], "/bin/sh", "-c",
        'printf "%s\\n" "$$" > "$1"; shift; exec "$@"', "b8-server", pidfile, binary,
    ]
    with trace.open("w", encoding="utf-8") as stderr:
        timer = spawn_process(
            cmd, cwd=work, env=env, stdout=subprocess.PIPE, stderr=stderr, text=True,
        )
        try:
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
        finally:
            timer.stdout.close()
            unregister_process(timer)
    expected_exit = -signal.SIGTERM if system == "Darwin" else 128 + signal.SIGTERM
    require(timer.returncode == expected_exit, f"unexpected server exit {timer.returncode}")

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
    rss = rss_bytes(trace.read_text(errors="replace"), system)
    result.update(server_peak_rss_bytes=rss, rss_kib_per_connection=rss / (1024 * width))
    return result


def measure_spawn(binary, tasks, work, env, system):
    stdout, stderr = command(
        [*TIME_COMMANDS[system], binary], cwd=work, env={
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
            "peak_rss_bytes": rss_bytes(stderr, system)}


def probe_file_backends(system, requested, binary, work, env):
    results = {}
    for backend in ("kqueue", "epoll", "io_uring"):
        if backend not in FILE_BACKENDS[system]:
            results[backend] = {"status": "skipped", "reason": f"{backend} is not applicable on {system}"}
            continue
        if backend not in requested:
            results[backend] = {"status": "skipped", "reason": "backend was not selected"}
            continue
        setting = "1" if backend == "io_uring" else "0"
        selected = value(binary, "--probe", cwd=work, env={**env, "KEEL_IO_URING": setting})
        probe = {"selected_backend": selected, "environment": {"KEEL_IO_URING": setting}}
        # The actual runtime probes the kernel via raw syscalls and falls back
        # to epoll if ring setup, op probing or registration is unavailable.
        if backend == "io_uring" and selected == "epoll":
            results[backend] = {
                **probe, "status": "skipped",
                "reason": "Keel selected epoll because the required io_uring kernel operations or setup "
                          "are unavailable, possibly blocked by the container",
            }
        else:
            require(selected == backend, f"Keel selected {selected!r} while probing {backend}")
            results[backend] = {**probe, "status": "ok"}
    return results


def measure_file_read(backend, binary, fixture, reads, work, env):
    output = value(binary, fixture, str(reads), cwd=work, env=env)
    match = re.fullmatch(r"file (\w+) (\d+) (\d+) (\d+)", output)
    require(match, f"invalid file I/O output: {output!r}")
    selected = match[1]
    count, elapsed, checksum = map(int, match.groups()[1:])
    require(selected == backend, f"Keel selected {selected!r} during the {backend} file benchmark")
    cycles, remainder = divmod(reads, FILE_BLOCKS)
    expected = (cycles * sum(range(FILE_BLOCKS)) + sum(range(remainder))) * FILE_BLOCK_BYTES
    require(count == reads and elapsed > 0 and checksum == expected,
            f"file I/O count, duration or checksum mismatch: {output!r}")
    return {
        "backend": backend, "reads": count, "checksum": checksum, "wall_ms": elapsed / 1e6,
        "reads_per_second": reads * 1e9 / elapsed,
        "mib_per_second": reads * FILE_BLOCK_BYTES * 1e9 / (elapsed * 1024**2),
    }


def file_comparison(args, work, env, runtime, system):
    native = FILE_BACKENDS[system]
    requested = native if args.io_backends == "auto" else args.io_backends.split(",")
    binary = work / "file_io"
    if any(backend in native for backend in requested):
        libraries = ["-ldl", "-lm"] if system == "Linux" else []
        command([
            "clang", "-std=c17", "-O3", "-Wall", "-Wextra", "-Werror", "-pthread",
            "-I", ROOT / "include", SUITE / "c/file_io.c", runtime, *libraries, "-o", binary,
        ], cwd=work, env=env)
    backends = probe_file_backends(system, requested, binary, work, env)
    profiles = [backend for backend in requested if backends[backend]["status"] == "ok"]
    samples = {backend: [] for backend in profiles}
    reads = SMOKE_FILE_READS if args.smoke else FILE_READS
    if profiles:
        fixture = work / "file-io.bin"
        fixture.write_bytes(b"".join(bytes([byte]) * FILE_BLOCK_BYTES for byte in range(FILE_BLOCKS)))
        for index in range(-WARMUP, args.rounds):
            offset = max(0, index) % len(profiles)
            for backend in profiles[offset:] + profiles[:offset]:
                label = "warmup" if index < 0 else f"round {index + 1}/{args.rounds}"
                print(f"C {reads} {backend} {label}", file=sys.stderr, flush=True)
                row = measure_file_read(
                    backend, binary, fixture, reads, work, {**env, **backends[backend]["environment"]},
                )
                if index >= 0:
                    samples[backend].append(row)
    return {
        "mode": args.io_backends,
        "requested_backends": list(requested),
        "block_bytes": FILE_BLOCK_BYTES,
        "fixture_blocks": FILE_BLOCKS,
        "batch_depth": FILE_BATCH_DEPTH,
        "reads_per_round": reads,
        "backends": backends,
    }, {
        backend: summarize(rows, FILE_MEASURES) for backend, rows in samples.items()
    }


def summarize(rows, names):
    columns = {name: [row[name] for row in rows] for name in names}
    return {
        **{
            label: {name: aggregate(values) for name, values in columns.items()}
            for label, aggregate in (("median", statistics.median), ("min", min), ("max", max))
        },
        "rounds": rows,
    }


def measure_rounds(rounds, widths, tasks, binaries, loadgen, work, env, system):
    profiles = list(PROFILES)
    network = {profile: {str(width): [] for width in widths}
               for profile in profiles if (profile, "server") in binaries}
    spawn = {profile: [] for profile in profiles}
    for index in range(-WARMUP, rounds):
        offset = max(0, index) % len(profiles)
        order = profiles[offset:] + profiles[:offset]
        label = "warmup" if index < 0 else f"round {index + 1}/{rounds}"
        for width in widths:
            for profile in order:
                if profile not in network:
                    continue
                print(f"A {width} {profile} {label}", file=sys.stderr, flush=True)
                row = measure_connections(binaries[profile, "server"], loadgen, width, work, env, system)
                if index >= 0:
                    network[profile][str(width)].append(row)
        for profile in order:
            print(f"B {tasks} {profile} {label}", file=sys.stderr, flush=True)
            row = measure_spawn(binaries[profile, "spawn"], tasks, work, env, system)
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
    for profile, reason in config.get("skipped_http_profiles", {}).items():
        lines.extend(["", f"Skipped HTTP profile `{profile}`. {reason}"])
    lines.extend([
        "",
        "## Task spawn, barrier and teardown",
        "",
        "| Profile | Scheduling Model | Tasks | Wall (ms) | Peak RSS (bytes) | Sum |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ])
    for profile, data in spawn.items():
        m, first = data["median"], data["rounds"][0]
        scheduling = SPAWN_SCHEDULING[profile].format(tasks=first["tasks"])
        lines.append(
            f"| {profile} | {scheduling} | {first['tasks']:,} | {m['wall_ms']:.3f} | "
            f"{m['peak_rss_bytes']:,.0f} | {first['checksum']} |"
        )
    if "file_io" in config:
        lines.extend(render_file_comparison(config["file_io"], report["metrics"]["file_io"]))
    lines.extend([
        "", "## Provenance", "", "```json", json.dumps(meta, indent=2), "```", "",
        f"Report JSON SHA-256 `{digest}`", "",
    ])
    return "\n".join(lines)


def render_file_comparison(config, metrics):
    lines = [
        "", "## Keel positional file I/O", "",
        f"Buffered reads of {config['block_bytes']:,} bytes with up to {config['batch_depth']} in flight. "
        "Timings include submission and completion of each batch.",
        "",
        "| Backend | Actual backend | Status | Reads | Wall (ms) | Reads/s | MiB/s | Checksum |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for backend, probe in config["backends"].items():
        selected = probe.get("selected_backend", "—")
        if probe["status"] == "skipped":
            lines.append(f"| {backend} | {selected} | Skipped | — | — | — | — | — |")
        else:
            data = metrics[backend]
            m, first = data["median"], data["rounds"][0]
            lines.append(
                f"| {backend} | {selected} | Measured | {first['reads']:,} | {m['wall_ms']:.3f} | "
                f"{m['reads_per_second']:,.1f} | {m['mib_per_second']:,.1f} | {first['checksum']} |"
            )
    for backend, probe in config["backends"].items():
        if probe["status"] == "skipped":
            lines.extend(["", f"`{backend}` skipped. {probe['reason']}."])
    return lines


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
        backups = {}
        for name in ("results.json", "results.md"):
            target = directory / name
            backup = stage / f"previous-{name}"
            if target.exists():
                os.link(target, backup)
                backups[name] = backup
            else:
                backups[name] = None
        try:
            os.replace(stage / "results.json", directory / "results.json")
            os.replace(stage / "results.md", directory / "results.md")
        except BaseException:
            for name, backup in backups.items():
                target = directory / name
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(backup, target)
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
    system = platform.system()
    require(system in TIME_COMMANDS and platform.machine() in GO_ARCHITECTURES,
            "measurements require native macOS or Linux on arm64 or x86_64")
    source_compiler, source_runtime, source_compact = compiler_artifacts(args.keelc)
    nofile = descriptor_budget(system)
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
        env = environment(work, cores, system)
        toolchain, compiler, runtime, compact = isolate_toolchain(
            work, source_compiler, source_runtime, source_compact,
        )
        head = value("git", "-C", ROOT, "rev-parse", "HEAD")
        extract_stdlib(work, env, head, toolchain)
        meta = provenance(
            args, source_compiler, source_runtime, source_compact,
            compiler, runtime, compact, toolchain, cores, work, env, system,
        )
        binaries, loadgen = build(work, env, compiler, system)
        metrics = measure_rounds(args.rounds, widths, tasks, binaries, loadgen, work, env, system)
        file_config, metrics["file_io"] = file_comparison(args, work, env, runtime, system)
    report = {
        "schema_version": "1.0", "suite": SUITE.name,
        "provenance": meta,
        "configuration": {
            "requested_connection_counts": requested,
            "measured_connection_counts": widths,
            "skipped_connection_counts": skipped,
            "skipped_http_profiles": {
                profile: "The HTTP baseline uses Darwin kqueue."
                for profile in PROFILES if (profile, "server") not in binaries
            },
            "requests_per_active_connection": REQUESTS_PER_ACTIVE,
            "heartbeat_period_ms": 100,
            "upstream_delay_ms": 5,
            "spawn_tasks": tasks,
            "spawn_workers": SPAWN_WORKERS,
            "nofile": nofile,
            "file_io": file_config,
        },
        "metrics": metrics,
    }
    publish_reports(report, args.out_dir)


def main(argv=None):
    previous_sigterm = signal.signal(signal.SIGTERM, handle_sigterm)
    try:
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
    finally:
        terminate_process_groups()
        signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    sys.exit(main())
