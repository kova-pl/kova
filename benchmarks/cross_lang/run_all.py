"""Build and verify the pinned macOS arm64 cross-language baseline."""

import argparse
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import selectors
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

SUITE = Path(__file__).resolve().parent
ROOT = SUITE.parent.parent
WORK = ROOT / "build/wave-prod-bench"
KEEL = ROOT / "build/macos-arm64-release/keelc"
BASE_STDLIB = "b30d50693d7bbc4113b3f8dc5d0576cb340fa377"
DARWIN_TIME = "/usr/bin/time"

B1 = "b1_concurrency"
B2 = "b2_gc_tail_latency"
B3 = "b3_http_api"
B4 = "b4_cpu_compute"
B5 = "b5_dispatch_gen"
B6 = "b6_ergonomics"
WORKLOADS = (B1, B2, B3, B4, B5, B6)
LANGUAGES = ("keel-o3", "go", "rust-release", "c")
DISPATCH_LANGUAGES = ("keel-o0", *LANGUAGES)
BUILD_PROFILES = (*DISPATCH_LANGUAGES, "rust-debug")

TRANSFERS = 100_000
LIVE_GRAPH_BYTES = 256 * 1024**2
HEAP_REQUESTS = 50_000
HTTP_REQUESTS = 10_000
HTTP_WARMUP_PER_CONNECTION = 16
HTTP_WIDTHS = (32, 64)
DISPATCH_ITERATIONS = 5_000_000

# Independent expectations: closed forms for B1 and the graph, canonical
# formatted fixtures for B2, SHA-256 from hashlib, BLAKE3 from std.crypto,
# and integer recurrence / regular-language membership for B4 and B5.
FAN_IN = ("100000", "5000050000", "333338333350000")
HEAP = ("34376251456", "3287512031600000")
CPU = (
    "aa2e496824bd3b8ade7f4830fe6bb21c1096a1163367ad887be78f178ca902ac",
    "2dffbf74977c4b6bb54adaf3865e383c86f52fad8fb5ff16ec75fd02199d699f",
    "10002000",
)
DISPATCH = {"0": "2142414646", "1": "882769167"}
PHASES = ("dynamic", "direct", "generator", "plain")
LABELS = {
    "keel-o0": "Keel -O0",
    "keel-o3": "Keel -O3",
    "go": "Go",
    "rust-release": "Rust release",
    "rust-debug": "Rust debug",
    "c": "Apple Clang -O3",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(args, *, env=None, data=None, timeout=180):
    args = list(map(str, args))
    with subprocess.Popen(
        args, cwd=WORK, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(data, timeout=timeout)
        except BaseException:
            # A wrapper such as time(1) or the Go driver may own children.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
    require(proc.returncode == 0, f"{' '.join(args)} exited {proc.returncode}\n"
            f"{out.decode(errors='replace')[:2000]}{err.decode(errors='replace')[:6000]}")
    return out, err


def value(*args):
    out, _ = command(args)
    return out.decode().strip()


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def runtime_archive():
    compiler_dir = KEEL.resolve().parent
    installed = compiler_dir.parent / "lib/libkeel_rt.a"
    return installed if installed.is_file() else compiler_dir / "libkeel_rt.a"


def artifact_identity():
    return {"keelc_sha256": sha256(KEEL), "libkeel_rt_sha256": sha256(runtime_archive())}


def toolchain():
    require(platform.system() == "Darwin" and platform.machine() == "arm64",
            "this baseline requires native macOS arm64")
    runtime = runtime_archive()
    require(os.access(KEEL, os.X_OK) and runtime.is_file(),
            f"expected the read-only compiler and runtime under {KEEL.parent}")
    git_revision = value("git", "-C", ROOT, "rev-parse", "HEAD")
    git_dirty = bool(value("git", "-C", ROOT, "status", "--porcelain", "--untracked-files=normal"))
    go = value("env", "GOTOOLCHAIN=local", "GOENV=off", "go", "version")
    rust = value("rustc", "--version")
    clang = value("clang", "--version")
    require(go == "go version go1.27.3 darwin/arm64", f"expected Go 1.27.3 darwin/arm64, got {go}")
    require(rust == "rustc 1.96.1 (31fca3adb 2026-06-26)", f"expected Rust 1.96.1, got {rust}")
    require(value("rustc", "-vV").splitlines().count("host: aarch64-apple-darwin") == 1,
            "expected a native arm64 Rust toolchain")
    require(clang.splitlines()[0] == "Apple clang version 21.0.0 (clang-2100.1.1.101)"
            and "Target: arm64-apple-darwin" in clang, f"expected pinned Apple Clang 21, got {clang}")
    symbols = value("nm", "-gU", runtime)
    native_http = re.search(r" T _(keel_http_wire_open|keel_http_conn_create)$", symbols, re.M) is not None
    revision = git_revision if native_http else BASE_STDLIB
    archive, _ = command(["git", "-C", ROOT, "archive", revision, "std"])
    command(["/usr/bin/tar", "-xf", "-", "-C", WORK], data=archive)
    if native_http:
        http_sources = "\n".join(p.read_text() for p in sorted((WORK / "std/http").glob("*.keel")))
        require("pub struct HttpKeepAliveConn" in http_sources, "runtime supports HTTP framing but the std snapshot lacks HttpKeepAliveConn")
    # Pre-Wave-2 keelc rejects --version. Keep the exact executable and archive
    # digests as identifiers even when a later compiler also reports a version.
    probe = subprocess.run([KEEL, "--version"], cwd=WORK, capture_output=True, text=True, timeout=10)
    version = probe.stdout.strip() if probe.returncode == 0 else "version command unavailable"
    return {
        "keel": {
            "version": version,
            "path": str(KEEL.relative_to(ROOT)),
            **artifact_identity(),
            "stdlib_revision": revision,
            "stdlib_tree": value("git", "-C", ROOT, "rev-parse", f"{revision}:std"),
            "http_adapter": "native" if native_http else "legacy",
        },
        "go": go,
        "rustc": rust,
        "clang": clang,
        "strip": value("xcrun", "--find", "strip"),
        "host": {
            "cpu": value("sysctl", "-n", "machdep.cpu.brand_string"),
            "logical_cpus": int(value("sysctl", "-n", "hw.logicalcpu")),
            "memory_bytes": int(value("sysctl", "-n", "hw.memsize")),
            "macos": value("sw_vers", "-productVersion"),
            "os_build": value("sw_vers", "-buildVersion"),
            "kernel": value("uname", "-smr"),
            "load_average_start": list(os.getloadavg()),
        },
        "repo_revision_at_start": git_revision,
        "git_dirty": git_dirty,
        "stdlib_tree_sha": value("git", "-C", ROOT, "rev-parse", f"{git_revision}:std"),
    }


def environment():
    return {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(WORK),
        "GOCACHE": str(WORK / "go-cache"),
        "GOMODCACHE": str(WORK / "go-mod-cache"),
        "GOPATH": str(WORK / "go"),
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
        "GOMAXPROCS": str(os.cpu_count()),
        "GODEBUG": "",
    }


def source_files(workload, extension, adapter):
    entry = adapter if workload == B3 and extension == "keel" else "main"
    files = [SUITE / workload / f"{entry}.{extension}"]
    if workload == B2 or workload == B6:
        heap_ext = "h" if extension == "c" else extension
        files.append(SUITE / B2 / f"heap.{heap_ext}")
    if workload == B4 or workload == B6:
        cpu_ext = "h" if extension == "c" else extension
        files.append(SUITE / B4 / f"cpu.{cpu_ext}")
    if workload in (B2, B3, B6):
        order_ext = "h" if extension == "c" else extension
        files.append(SUITE / "order" / f"order.{order_ext}")
    if workload == B3 and extension == "keel":
        files.append(SUITE / B3 / "api.keel")
    return files


def staged(files, workload, extension):
    dest = WORK / "sources" / workload / extension
    dest.mkdir(parents=True, exist_ok=True)
    return [Path(shutil.copyfile(src, dest / src.name)) for src in files]


def profile_extension(profile):
    if profile.startswith("keel-"):
        return "keel"
    if profile.startswith("rust-"):
        return "rs"
    return profile


def compile_spec(workload, profile, adapter, output):
    ext = profile_extension(profile)
    files = source_files(workload, ext, adapter)
    if ext in ("go", "keel"):
        inputs = staged(files, workload, ext)
        if ext == "go":
            return ["go", "build", "-trimpath", "-o", output, *inputs]
        opt = "-O0" if profile == "keel-o0" else "-O3"
        return [KEEL, "build", inputs[0], opt, "-o", output]
    if ext == "rs":
        profile_flags = (["-C", "opt-level=0", "-C", "debuginfo=2"] if profile == "rust-debug"
                         else ["-C", "opt-level=3", "-C", "debug-assertions=no"])
        return ["rustc", "--edition=2024", *profile_flags, files[0], "-o", output]
    return ["clang", "-std=c17", "-D_DARWIN_C_SOURCE", "-O3", "-Wall", "-Wextra",
            "-Werror", "-pthread", files[0], "-o", output]


def rss_bytes(stderr):
    match = re.search(rb"^\s*(\d+)\s+maximum resident set size\s*$", stderr, re.M)
    require(match, f"missing Darwin time(1) Peak RSS\n{stderr.decode(errors='replace')[:3000]}")
    return int(match[1])


def timed(args, env, seed=None, timeout=120):
    before = time.perf_counter_ns()
    stdout, stderr = command([DARWIN_TIME, "-l", *args], env=env,
                             data=seed.encode() if seed else None, timeout=timeout)
    return stdout.decode().splitlines(), rss_bytes(stderr), time.perf_counter_ns() - before


def fields(line, size, label):
    items = line.split()
    require(len(items) == size and items[0] == label, f"invalid {label} output: {line!r}")
    return items[1:]


def ns(text):
    duration = int(text)
    require(duration > 0, f"invalid duration {text!r}")
    return duration


def cpu_result(lines):
    require(len(lines) == 1, "B4 requires one CPU measurement")
    elapsed, *checksums = fields(lines[0], 5, "cpu")
    require(tuple(checksums) == CPU, f"B4 digest mismatch: {checksums}")
    return {"elapsed_ns": ns(elapsed), "sha256": checksums[0], "blake3": checksums[1],
            "regex_checksum": int(checksums[2])}


def heap_result(lines, profile):
    require(len(lines) == HEAP_REQUESTS + 1, "B2 requires exactly 50,000 latency samples")
    elapsed, graph, requests, cycles = fields(lines[0], 5, "heap")
    require((graph, requests) == HEAP, f"B2 checksum mismatch: graph={graph} requests={requests}")
    gc = int(cycles)
    require(gc > 0 if profile == "go" else gc == -1, f"unexpected B2 GC cycle count: {gc}")
    samples = sorted(ns(latency) for latency in lines[1:])
    return {
        "elapsed_ns": ns(elapsed),
        "live_graph_bytes": LIVE_GRAPH_BYTES,
        "graph_checksum": int(graph),
        "order_checksum": int(requests),
        "requests": len(samples),
        "p50_ns": samples[24_999],
        "p99_ns": samples[49_499],
        "p999_ns": samples[49_949],
        "max_ns": samples[-1],
        "go_gc_cycles": gc if gc >= 0 else None,
    }


def process_result(workload, profile, seed, lines, rss):
    if workload == B1:
        require(len(lines) == 1, "B1 requires one fan-in measurement")
        elapsed, *checksums = fields(lines[0], 5, "fan_in")
        require(tuple(checksums) == FAN_IN, f"B1 checksum mismatch: {checksums}")
        data = {"elapsed_ns": ns(elapsed), "transfers": TRANSFERS, "sum": int(checksums[1]),
                "sum_of_squares": int(checksums[2]), "ops_per_second": TRANSFERS * 1e9 / int(elapsed)}
    elif workload == B2:
        data = heap_result(lines, profile)
        require(rss >= LIVE_GRAPH_BYTES, f"B2 Peak RSS {rss} is smaller than the live graph")
    elif workload == B4:
        data = cpu_result(lines)
    else:
        phases = PHASES + (("context",) if profile.startswith("keel-") else ())
        require(len(lines) == len(phases), f"B5 requires per-phase measurements for {profile}")
        durations = {}
        for phase, line in zip(phases, lines):
            elapsed, checksum = fields(line, 3, phase)
            require(checksum == DISPATCH[seed], f"B5 {phase} checksum mismatch: {checksum}")
            durations[phase] = ns(elapsed)
        data = {"iterations_per_phase": DISPATCH_ITERATIONS, "seed": seed,
                "checksum": int(DISPATCH[seed]), "phase_ns": durations}
    data["peak_rss_bytes"] = rss
    return data


def http_result(binary, loadgen, width, env):
    pidfile = WORK / "http-server.pid"
    trace = WORK / "http-server.time"
    pidfile.unlink(missing_ok=True)
    env = {**env, "BENCH_HTTP_WORKERS": str(width)}
    # The shell execs the server. time(1) reaps the same PID and reports only
    # server RSS. The Go driver is launched outside this process group.
    args = [DARWIN_TIME, "-l", "/bin/sh", "-c",
            'printf "%s\\n" "$$" > "$1"; shift; exec "$@"', "bench-server", pidfile, binary]
    with trace.open("wb") as stderr, subprocess.Popen(
        args, cwd=WORK, env=env, stdout=subprocess.PIPE, stderr=stderr, start_new_session=True,
    ) as timer:
        try:
            with selectors.DefaultSelector() as events:
                events.register(timer.stdout, selectors.EVENT_READ)
                require(events.select(timeout=15), "HTTP server did not announce a port")
                line = timer.stdout.readline().decode().strip()
            port = int(fields(line, 2, "ready")[0])
            output, _ = command([
                loadgen, "-port", port, "-workers", width, "-requests", HTTP_REQUESTS,
                "-warmup", HTTP_WARMUP_PER_CONNECTION,
            ], env=env, timeout=90)
            data = json.loads(output)
            require(data["requests"] == HTTP_REQUESTS and data["workers"] == width and
                    data["errors"] == 0 and data["new_connections"] == 0,
                    f"HTTP response validation or keep-alive failed: {data}")
            require(0 < data["p50_ns"] <= data["p99_ns"] <= data["p999_ns"] <= data["max_ns"],
                    f"invalid HTTP latency summary: {data}")
            require(timer.poll() is None, "HTTP server exited during measurement")
        finally:
            if timer.poll() is None:
                try:
                    pid = int(pidfile.read_text())
                    os.kill(pid, signal.SIGTERM)
                    timer.wait(timeout=5)
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(timer.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    timer.wait()
    data["server_peak_rss_bytes"] = rss_bytes(trace.read_bytes())
    return data


def sloc(files):
    # Suite sources use line comments and no multiline block comments.
    return sum(bool(line.strip()) and not line.lstrip().startswith("//")
               for file in files for line in file.read_text().splitlines())


def rotated(profiles, index):
    shift = index % len(profiles)
    return profiles[shift:] + profiles[:shift]


def record(results, workload, profile, round_index, measure, width=None):
    tag = "warmup" if round_index < 0 else f"round {round_index+1}"
    label = f"{profile}/{width}" if width else profile
    print(f"{workload} {label} {tag}", file=sys.stderr, flush=True)
    try:
        data = measure()
    except (ValueError, subprocess.SubprocessError, OSError) as err:
        raise ValueError(f"{workload} {label} {tag}: {err}") from err
    if round_index >= 0:
        data.update(profile=profile, round=round_index + 1)
        results[workload].append(data)


def runtime_workloads(results, meta, env, rounds, warmup, b3_conns):
    adapter = meta["keel"]["http_adapter"]
    loadgen = WORK / "loadgen"
    command(["go", "build", "-trimpath", "-o", loadgen, SUITE / "loadgen.go"], env=env)
    for workload in WORKLOADS[:-1]:
        profiles = DISPATCH_LANGUAGES if workload == B5 else LANGUAGES
        binaries = {}
        for profile in profiles:
            output = WORK / f"{workload}-{profile}"
            command(compile_spec(workload, profile, adapter, output), env=env)
            binaries[profile] = output
        widths = b3_conns if workload == B3 else (None,)
        for width in widths:
            for index in range(-warmup, rounds):
                for profile in rotated(profiles, max(index, 0)):
                    binary = binaries[profile]

                    def measure():
                        if width:
                            return http_result(binary, loadgen, width, env)
                        seed = str(index % 2) if workload == B5 else "0" if workload == B4 else None
                        lines, rss, _ = timed([binary], env, seed)
                        return process_result(workload, profile, seed, lines, rss)

                    record(results, workload, profile, index, measure, width)


def build_workload(results, meta, env, rounds, warmup):
    adapter = meta["keel"]["http_adapter"]
    profiles = BUILD_PROFILES
    cold_cache = WORK / "go-cold-cache"
    binaries = {profile: WORK / f"b6-{profile}" for profile in profiles}
    specs = {profile: compile_spec(B6, profile, adapter, binaries[profile]) for profile in profiles}
    src_counts = {profile: sloc(source_files(B6, profile_extension(profile), adapter)) for profile in profiles}
    for index in range(-warmup, rounds):
        for profile in rotated(profiles, max(index, 0)):
            binary = binaries[profile]

            def measure():
                binary.unlink(missing_ok=True)
                build_env = env
                if profile == "go":
                    if cold_cache.exists():
                        shutil.rmtree(cold_cache)
                    cold_cache.mkdir()
                    build_env = {**env, "GOCACHE": str(cold_cache)}
                _, rss, elapsed = timed(specs[profile], build_env, timeout=180)
                command([meta["strip"], "-S", "-x", binary], env=env)
                return {"compile_ns": elapsed, "compiler_peak_rss_bytes": rss,
                        "stripped_bytes": binary.stat().st_size, "sloc": src_counts[profile]}

            record(results, B6, profile, index, measure)
    # Exercise the exact stripped artifacts from the final measured round.
    for profile, binary in binaries.items():
        print(f"{B6} {profile} stripped correctness", file=sys.stderr, flush=True)
        lines, rss, _ = timed([binary], env, "0", timeout=180)
        cpu_result(lines[:1])
        heap_result(lines[1:], profile)
        require(rss >= LIVE_GRAPH_BYTES, f"B6 {profile} combined program did not retain the live graph")


WASM_FIXTURE = ROOT / "tests/wasm/fixtures/layered"
WASM_PROBE = """
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {join} from "node:path";
import {pathToFileURL} from "node:url";

const [single, layered] = process.argv.slice(1);
const {instance} = await WebAssembly.instantiate(await readFile(single));
assert.equal(instance.exports.keel_fn_main(), 42n);
const {createLoader} = await import(pathToFileURL(join(layered, "keel-loader.mjs")));
const fetched = new Set();
const loader = await createLoader("https://keel.test/importmap.json", {
    async fetch(url) {
        const name = new URL(url).pathname.slice(1);
        assert.match(name, /^[\\w.-]+$/);
        fetched.add(name);
        return new Response(await readFile(join(layered, name)), {
            headers: {"Content-Type": name.endsWith(".wasm") ? "application/wasm" : "application/json"},
        });
    },
});
assert.equal(await loader.run(), 42n);
console.log(JSON.stringify([...fetched].sort()));
"""


def wasm_closure(env):
    node = shutil.which("node")
    require(node, "--wasm-closure requires Node.js")
    source = WORK / "pure.keel"
    source.write_text("fn main() -> i64 { return 42 }\n")
    single = WORK / "standalone.wasm"
    app = shutil.copytree(WASM_FIXTURE, WORK / "wasm-fixture")
    layered = WORK / "wasm-layered"
    flags = ["--target=wasm32-unknown-unknown", "-Oz"]
    command([KEEL, "build", source, *flags, "--wasm-chunks=single", "-o", single], env=env)
    command([KEEL, "build", app, *flags, "--wasm-chunks=layered", "-o", layered], env=env)
    fetched, _ = command([node, "--input-type=module", "-e", WASM_PROBE, single, layered], env=env)
    imports = json.loads((layered / "importmap.json").read_text())["imports"]

    def chunk(package):
        matches = [name for key, name in imports.items() if key.startswith(f"keel:{package}@")]
        require(len(matches) == 1, f"expected one WASM chunk for {package}")
        return layered / matches[0]

    runtime = chunk("keel_rt_core")
    std_core = chunk("std_core")
    scripts = [layered / "keel-loader.mjs", layered / "keel-wasm-host.mjs"]
    startup = scripts + [layered / name for name in json.loads(fetched)]
    groups = {
        "Standalone -Oz (return 42)": [single],
        "keel_rt_core": [runtime],
        "keel_rt_core + std_core (L0)": [runtime, std_core],
        "L0 + loader + host JS": [runtime, std_core, *scripts],
        "Layered app cold run (including manifest and fetched chunks)": startup,
    }
    rows = {}
    for label, paths in groups.items():
        files = {}
        for path in dict.fromkeys(paths):
            data = path.read_bytes()
            files[path.name] = {"raw_bytes": len(data), "gzip_bytes": len(gzip.compress(data, mtime=0))}
        rows[label] = {key: sum(file[key] for file in files.values()) for key in ("raw_bytes", "gzip_bytes")}
        rows[label]["files"] = files
    return rows


def summarize_rounds(results):
    summary = {}
    for workload, samples in results.items():
        groups = {}
        for sample in samples:
            group = groups.setdefault((sample["profile"], sample.get("workers") if workload == B3 else None), {})
            for key, value in sample.items():
                if type(value) in (int, float) and key != "round":
                    group.setdefault(key, []).append(value)
                elif key == "phase_ns":
                    for phase, duration in value.items():
                        group.setdefault(f"phase_ns.{phase}", []).append(duration)
        summary[workload] = [
            {"profile": profile, **({"connections": width} if width is not None else {}),
             "metrics": {key: {"median": statistics.median(values), "min": min(values), "max": max(values)}
                         for key, values in series.items()}}
            for (profile, width), series in groups.items()
        ]
    return summary


def report_markdown(report, json_sha256):
    meta = report["toolchain"]
    keel = meta["keel"]
    host = meta["host"]
    results = report["benchmarks"]
    lines = [
        "# Keel cross-language benchmark",
        "",
        f"{host['cpu']} · {host['logical_cpus']} logical CPUs · {host['memory_bytes'] // 1024**3} GiB RAM · macOS {host['macos']} ({host['os_build']})",
        f"{report['warmup_rounds']} warmup and {report['measured_rounds']} measured rounds per row. Tables show medians of per-round measurements.",
        "",
        f"- Keel std snapshot `{keel['stdlib_revision']}` · HTTP adapter `{keel['http_adapter']}`",
        f"- {meta['go']} · {meta['rustc']} · {meta['clang'].splitlines()[0]}",
        "",
        "## Provenance", "", "```json",
        json.dumps(report["provenance"], indent=2),
        "```", "", f"Report JSON SHA-256 `{json_sha256}`", "",
    ]

    def table(title, columns):
        lines.extend([f"## {title}", "", "| " + " | ".join(columns) + " |",
                      "| " + " | ".join(["---", *["---:"] * (len(columns)-1)]) + " |"])

    def row(*columns):
        lines.append("| " + " | ".join(map(str, columns)) + " |")

    def median(rows, key, scale=1):
        return statistics.median(item[key] for item in rows) / scale

    def samples(workload, profile, width=None):
        return [r for r in results[workload] if r["profile"] == profile and
                (width is None or r["workers"] == width)]

    mib = 1024**2
    table("B1 · Four-worker MPMC fan-in", ["Profile", "Transfers/s", "Wall ms", "Peak RSS MiB"])
    for profile in LANGUAGES:
        logs = samples(B1, profile)
        row(LABELS[profile], f"{median(logs, 'ops_per_second'):,.0f}",
            f"{median(logs, 'elapsed_ns', 1e6):.2f}", f"{median(logs, 'peak_rss_bytes', mib):.2f}")
    lines.append("")
    table("B2 · Retained-heap request latency", ["Profile", "P50 µs", "P99 µs", "P99.9 µs", "Max µs", "Peak RSS MiB", "Go GC cycles"])
    for profile in LANGUAGES:
        logs = samples(B2, profile)
        row(LABELS[profile], *[f"{median(logs, k, 1e3):.2f}" for k in ("p50_ns", "p99_ns", "p999_ns", "max_ns")],
            f"{median(logs, 'peak_rss_bytes', mib):.2f}",
            f"{median(logs, 'go_gc_cycles'):g}" if profile == "go" else "—")
    lines.append("")
    table("B3 · HTTP/1.1 keep-alive", ["Profile", "Connections", "QPS", "P50 µs", "P99 µs", "P99.9 µs", "Errors", "Server RSS MiB"])
    for width in report["b3_conns"]:
        for profile in LANGUAGES:
            logs = samples(B3, profile, width)
            row(LABELS[profile], width, f"{median(logs, 'qps'):,.0f}",
                *[f"{median(logs, k, 1e3):.2f}" for k in ("p50_ns", "p99_ns", "p999_ns")],
                sum(r["errors"] for r in logs), f"{median(logs, 'server_peak_rss_bytes', mib):.2f}")
    lines.append("")
    table("B4 · Scalar SHA-256, BLAKE3 and Thompson NFA", ["Profile", "Wall ms", "Peak RSS MiB"])
    for profile in LANGUAGES:
        logs = samples(B4, profile)
        row(LABELS[profile], f"{median(logs, 'elapsed_ns', 1e6):.2f}", f"{median(logs, 'peak_rss_bytes', mib):.2f}")
    lines.append("")
    table("B5 · Dispatch and iteration", ["Profile", "Dynamic ms", "Direct ms", "Generator ms", "Plain ms", "Context ms", "Peak RSS MiB"])
    for profile in DISPATCH_LANGUAGES:
        logs = samples(B5, profile)
        phase_times = [r["phase_ns"] for r in logs]
        row(LABELS[profile], *[f"{median(phase_times, phase, 1e6):.2f}" for phase in PHASES],
            f"{median(phase_times, 'context', 1e6):.2f}" if "context" in phase_times[0] else "—",
            f"{median(logs, 'peak_rss_bytes', mib):.2f}")
    lines.append("")
    table("B6 · Cold compile of the B4+B2 program", ["Profile", "Compile ms", "Stripped KiB", "SLOC"])
    for profile in BUILD_PROFILES:
        logs = samples(B6, profile)
        row(LABELS[profile], f"{median(logs, 'compile_ns', 1e6):,.2f}",
            f"{median(logs, 'stripped_bytes', 1024):,.2f}", logs[0]["sloc"])
    if "wasm_closure" in report:
        lines.append("")
        table("WASM first-load bytes", ["Artifacts", "Raw bytes", "Gzip bytes"])
        for label, size in report["wasm_closure"].items():
            row(label, size["raw_bytes"], size["gzip_bytes"])
        lines.extend(["", "Gzip totals sum independently compressed files. The layered cold run "
                      "uses the compiler's layered test fixture and includes the files read by its loader."])
    lines.extend(["", "## Per-round measurements", ""])
    for workload, groups in report["summary"].items():
        lines.extend(["<details>", f"<summary>{workload}</summary>", ""])
        for group in groups:
            width = group.get("connections")
            label = LABELS[group["profile"]] + (f" · {width} connections" if width else "")
            logs = samples(workload, group["profile"], width)
            lines.extend([f"**{label}**", "",
                          "| Metric | Median | Min | Max | " + " | ".join(f"Round {r['round']}" for r in logs) + " |",
                          "| --- |" + " ---: |" * (3 + len(logs))])
            for key, stats in group["metrics"].items():
                if key.startswith("phase_ns."):
                    values = [r["phase_ns"][key.split(".", 1)[1]] for r in logs]
                else:
                    values = [r[key] for r in logs]
                row(key, stats["median"], stats["min"], stats["max"], *values)
            lines.append("")
        lines.extend(["</details>", ""])
    return "\n".join(lines)


def suite_digest(include_wasm):
    digest = hashlib.sha256()
    roots = (SUITE, WASM_FIXTURE) if include_wasm else (SUITE,)
    for root in roots:
        for path in sorted(root.rglob("*")):
            parts = path.relative_to(root).parts
            if path.name in {"results.json", "results.md"} or any(
                part.startswith(".") or part == "__pycache__" for part in parts
            ):
                continue
            if path.is_file():
                digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
                digest.update(bytes.fromhex(sha256(path)))
    return digest.hexdigest()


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
    markdown = report_markdown(report, hashlib.sha256(json_data).hexdigest())
    json_path = directory / "results.json"
    md_path = directory / "results.md"
    # Stage both files on the destination filesystem. Writers and the sync
    # verifier take the same lock across the two renames.
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".benchmark-"
    ) as staging:
        staged_json = Path(staging) / json_path.name
        staged_md = Path(staging) / md_path.name
        for path, data in ((staged_json, json_data), (staged_md, markdown.encode())):
            with path.open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        backup = Path(staging) / "previous.json"
        if json_path.exists():
            os.link(json_path, backup)
        staged_json.replace(json_path)
        try:
            staged_md.replace(md_path)
        except OSError:
            if backup.exists():
                backup.replace(json_path)
            else:
                json_path.unlink()
            raise
    return markdown


def verify_sync(directory):
    with report_lock(directory, fcntl.LOCK_SH):
        json_data = (directory / "results.json").read_bytes()
        markdown = (directory / "results.md").read_text(encoding="utf-8")
    report = json.loads(json_data)
    require(isinstance(report, dict), "invalid JSON report")
    meta = report.get("provenance")
    match = re.search(r"^## Provenance\n\n```json\n(.*?)\n```\n\nReport JSON SHA-256 `([0-9a-f]{64})`$",
                      markdown, re.M | re.S)
    require(isinstance(meta, dict) and match, "reports lack shared provenance metadata")
    md_meta = json.loads(match[1])
    require(isinstance(md_meta, dict), "invalid Markdown provenance metadata")
    for key in ("git_head_sha", "keelc_sha256"):
        require(isinstance(meta.get(key), str) and meta[key] and meta[key] == md_meta.get(key),
                f"reports disagree on {key}")
    require(match[2] == hashlib.sha256(json_data).hexdigest(),
            "reports come from different measurement runs")
    require(meta == md_meta, "reports disagree on provenance")


def run(rounds, warmup, b3_conns, include_wasm):
    WORK.mkdir(parents=True)
    try:
        env = environment()
        meta = toolchain()
        source_digest = suite_digest(include_wasm)
        print(json.dumps(meta, indent=2), file=sys.stderr, flush=True)
        results = {name: [] for name in WORKLOADS}
        runtime_workloads(results, meta, env, rounds, warmup, b3_conns)
        build_workload(results, meta, env, rounds, warmup)
        wasm = wasm_closure(env) if include_wasm else None
        require(all(meta["keel"][name] == digest for name, digest in artifact_identity().items()),
                "read-only Keel artifact changed during benchmarking")
        require(suite_digest(include_wasm) == source_digest, "benchmark sources changed during benchmarking")
        require(value("git", "-C", ROOT, "rev-parse", "HEAD") == meta["repo_revision_at_start"],
                "HEAD changed during benchmarking")
        meta["host"]["load_average_end"] = list(os.getloadavg())
        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        report = {
            "schema_version": 2,
            "provenance": {
                "git_head_sha": meta["repo_revision_at_start"],
                "git_dirty": meta["git_dirty"],
                "stdlib_tree_sha": meta["stdlib_tree_sha"],
                "keelc_sha256": meta["keel"]["keelc_sha256"],
                "libkeel_rt_sha256": meta["keel"]["libkeel_rt_sha256"],
                "platform": platform.platform(),
                "cpu": meta["host"]["cpu"],
                "rounds": rounds,
                "warmup": warmup,
                "timestamp_utc": timestamp,
            },
            "finished_at_utc": timestamp,
            "suite_sha256": source_digest,
            "measured_rounds": rounds,
            "warmup_rounds": warmup,
            "toolchain": meta,
            "b3_conns": b3_conns,
            "benchmarks": results,
            "summary": summarize_rounds(results),
        }
        if wasm is not None:
            report["wasm_closure"] = wasm
        print(publish_reports(report, SUITE))
    finally:
        shutil.rmtree(WORK)


def http_widths(text):
    try:
        widths = tuple(int(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected a comma-separated list of integers") from None
    if len(set(widths)) != len(widths) or any(not 1 <= width <= 256 for width in widths):
        raise argparse.ArgumentTypeError("expected distinct B3 connection counts in the load generator range 1–256")
    return widths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3, help="measured rounds per profile (default: 3)")
    parser.add_argument("--warmup", type=int, default=1, help="unmeasured rounds per profile (default: 1)")
    parser.add_argument("--b3-conns", type=http_widths, default=HTTP_WIDTHS,
                        help="B3 connection counts (default: 32,64)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verify-sync", action="store_true", help="verify the published JSON and Markdown without running benchmarks")
    modes.add_argument("--wasm-closure", action="store_true", help="measure and validate WASM first-load bytes with Node.js")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.warmup < 0:
        parser.error("--warmup must be non-negative")
    try:
        if args.verify_sync:
            verify_sync(SUITE)
            print("Benchmark JSON and Markdown are in sync.")
        else:
            run(args.rounds, args.warmup, args.b3_conns, args.wasm_closure)
    except (ValueError, subprocess.SubprocessError, OSError) as err:
        print(f"benchmark failed: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
