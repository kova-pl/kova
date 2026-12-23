#!/usr/bin/env python3
# verify_cmd: python3 -B -m unittest benchmarks.b7_json_string_cow.test_run && git diff --check
"""Run the B7 JSON and copy-on-write benchmark on macOS arm64."""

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
import signal
import statistics
import subprocess
import sys
import tempfile
import time

SUITE = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = REPO_ROOT
SOURCES = {
    "kova-o3": "kova/main.kova",
    "go": "go/main.go",
    "rust-release": "rust/main.rs",
    "c": "c/main.c",
}
LABELS = {
    "kova-o3": "Kova -O3",
    "go": "Go",
    "rust-release": "Rust release",
    "c": "Apple Clang -O3",
    "rust-serde-json": "Rust serde_json",
}
PHASES = ("unique_inplace", "shared_read", "fork_write")
WORKLOADS = ("json", *PHASES)
WARMUP = 1
FNV_OFFSET = 14695981039346656037
FNV_PRIME = 1099511628211
MASK64 = (1 << 64) - 1
PAYLOAD_SUFFIX = "-retained warehouse payload for inventory reconciliation and carrier handoff"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def compiler_candidates():
    candidates = []
    kova_bin = os.environ.get("KOVA_BIN")
    if kova_bin:
        candidates.append(Path(kova_bin).expanduser())
    roots = [REPO_ROOT]
    external_root = os.environ.get("KOVA_ROOT")
    if external_root:
        roots.append(Path(external_root).expanduser())
    for root in roots:
        candidates.extend((
            root / "build/kova",
            root / "build/macos-arm64-release/kova",
        ))
    return tuple(candidates)


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path, help="path to kova with its companion runtime")
    parser.add_argument("--rounds", type=positive_int, default=3, help="measured rounds (default 3)")
    parser.add_argument("--smoke", action="store_true", help="smaller inputs and one measured round")
    parser.add_argument("--verify-sync", action="store_true", help="verify the existing report pair")
    parser.add_argument("--serde-json", action="store_true", help="include the Rust serde_json rival specimen")
    parser.add_argument("--out-dir", type=Path, default=SUITE, help="report directory")
    args = parser.parse_args(argv)
    if args.smoke:
        args.rounds = 1
    return args


def command(args, *, cwd=ROOT, env=None, timeout=120):
    args = [str(arg) for arg in args]
    with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
    require(process.returncode == 0,
            f"{' '.join(args)} exited {process.returncode}\n"
            f"{stdout.decode(errors='replace')[:2000]}{stderr.decode(errors='replace')[:6000]}")
    return stdout, stderr


def value(*args, env=None):
    return command(args, env=env)[0].decode().strip()


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def compiler_paths(requested):
    candidates = compiler_candidates()
    compiler = requested or next((p for p in candidates if os.access(p, os.X_OK)), None)
    require(compiler is not None and compiler.is_file() and os.access(compiler, os.X_OK),
            f"cannot find executable kova: {compiler or ', '.join(map(str, candidates))}")
    compiler = compiler.resolve()
    candidates = (compiler.parent.parent / "lib/libkeel_rt.a", compiler.with_name("libkeel_rt.a"))
    archive = next((path for path in candidates if path.is_file()), None)
    require(archive is not None, f"cannot find companion libkeel_rt.a for {compiler}")
    compact_candidates = (
        compiler.parent.parent / "lib/libkeel_rt_compact.a",
        compiler.with_name("libkeel_rt_compact.a"),
    )
    compact_archive = next((path for path in compact_candidates if path.is_file()), None)
    return compiler, archive, compact_archive


def environment(work):
    return {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(work),
        "KOVA_CACHE_DIR": str(work / "kova-cache"),
        "GOCACHE": str(work / "go-cache"),
        "GOPATH": str(work / "go"),
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GOWORK": "off",
        "GO111MODULE": "off",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "GOFLAGS": "",
        "GOOS": "darwin",
        "GOARCH": "arm64",
        "CGO_ENABLED": "0",
        "GOGC": "100",
        "GOMEMLIMIT": "off",
        "GOMAXPROCS": str(os.cpu_count()),
        "GODEBUG": "",
    }


def provenance(args, compiler, archive, compact_archive, env):
    clang = value("clang", "--version", env=env)
    require(clang.startswith("Apple clang version"), "B7 requires Apple Clang")
    compact_selected = (compact_archive is not None and not env.get("KOVA_CRASH_OUT")
                        and env.get("KOVA_BENCH_BUILD") != "1")
    return {
        "git_head_sha": value("git", "rev-parse", "HEAD"),
        "git_dirty": bool(value("git", "status", "--porcelain", "--untracked-files=normal")),
        "kova_sha256": sha256(compiler),
        "libkeel_rt_sha256": sha256(archive),
        "libkeel_rt_compact_sha256": sha256(compact_archive) if compact_archive else None,
        "platform": platform.platform(),
        "cpu": value("sysctl", "-n", "machdep.cpu.brand_string"),
        "logical_cpus": int(value("sysctl", "-n", "hw.logicalcpu")),
        "memory_bytes": int(value("sysctl", "-n", "hw.memsize")),
        "rounds": args.rounds,
        "warmup": WARMUP,
        "smoke": args.smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "toolchains": {
            "kova": {
                "version": value(compiler, "--version", env=env),
                "path": str(compiler),
                "runtime_path": str(archive),
                "runtime_compact_path": str(compact_archive) if compact_archive else None,
                "runtime_selection": "compact+full" if compact_selected else "full",
                "runtime_selection_env": {
                    "KOVA_CRASH_OUT": env.get("KOVA_CRASH_OUT"),
                    "KOVA_BENCH_BUILD": env.get("KOVA_BENCH_BUILD"),
                },
                "stdlib_tree_at_head": value("git", "rev-parse", "HEAD:std"),
            },
            "go": value("go", "version", env=env),
            "rustc": value("rustc", "-vV", env=env),
            "clang": clang,
        },
        "source_sha256": {
            path: sha256(SUITE / path)
            for path in (
                "run.py",
                *SOURCES.values(),
                *(
                    (
                        "rust/serde_json_specimen/main.rs",
                        "rust/serde_json_specimen/Cargo.toml",
                        "rust/serde_json_specimen/Cargo.lock",
                    )
                    if args.serde_json
                    else ()
                ),
            )
        },
        "load_average_start": list(os.getloadavg()),
    }


def fixture_record(i):
    return {
        "id": i,
        "status": ("new", "backorder", "held")[i % 3],
        "currency": ("EUR", "USD", "JPY", "GBP")[i % 4],
        "description": (f'Order {i:06d} for the café and retail warehouse. The "priority" '
                        'shipment needs temperature checks.\nRoute: inbound\\west.'),
        "active": i % 5 != 0,
        "tags": [("wholesale", "retail")[i % 2], f"priority-warehouse-{i % 10000:04d}"],
        "items": [
            {
                "sku": f"SKU-{(i * 31 + j * 37) % 100000:05d}",
                "qty": (i * 7 + j * 11) % 41 - 10,
                "keep": (i + j) % 3 != 0,
                "payload": (f'Parcel {j} of order {i:06d} carries "fragile" stock; '
                            f'check the pallet seal at dock {(i + j) % 19:02d} before acceptance.'),
                "zones": [(i + j) % 19, (i * 3 + j * 5) % 31],
            }
            for j in range(2 + i % 4)
        ],
    }


def write_fixture(path, count):
    with path.open("w", encoding="utf-8", newline="\n") as file:
        for i in range(count):
            file.write(json.dumps(fixture_record(i), ensure_ascii=False) + "\n")


def fnv_update(data, checksum=FNV_OFFSET):
    for byte in data:
        checksum = ((checksum ^ byte) * FNV_PRIME) & MASK64
    return checksum


def json_reference(count):
    checksum = FNV_OFFSET
    total = 0
    for i in range(count):
        record = fixture_record(i)
        description = record["description"] + " | validated"
        items = [
            dict(item, qty=item["qty"] + i % 7, payload=item["payload"] + " | checked")
            for item in record["items"] if item["keep"]
        ]
        items.append(dict(sku="audit", qty=1, keep=True, payload=description, zones=[]))
        transformed = dict(record, status="processed" if record["status"] == "new"
                           and record["active"] else "queued", active=not record["active"],
                           description=description, tags=[*record["tags"], "audited"], items=items)
        encoded = json.dumps(transformed, ensure_ascii=False, separators=(",", ":"))
        checksum = fnv_update((encoded + "\n").encode(), checksum)
        total += record["id"] + sum(item["qty"] + sum(item["zones"]) for item in items)
    return {"fnv1a64": f"{checksum:016x}", "numeric_sum": total}


def cow_reference(count):
    strings = [f"slot-{i}" + (PAYLOAD_SUFFIX if i % 2 else "") for i in range(256)]
    scores = [len(s) + ord(s[-1]) for s in strings]
    initial = [3 * i + 1 for i in range(1024)]
    updates = [0] * len(initial)
    unique = shared = fork = 0
    for operation in range(count):
        index = (17 * operation + 5) % len(initial)
        delta = operation % 13 + 1
        updates[index] += delta
        value = initial[index]
        weight = scores[index % 256]
        unique += value + updates[index] + weight
        consumers = [(index + 257 * i) % len(initial) for i in range(4)]
        shared += sum(initial[j] + scores[j % 256] for j in consumers)
        fork += 2 * value + delta + weight + initial[(index + 1) % len(initial)]
    return {phase: {"checksum": checksum} for phase, checksum in zip(PHASES, (unique, shared, fork))}


def build(compiler, archive, work, env, include_serde_json=False):
    sources = dict(SOURCES)
    if include_serde_json:
        sources["rust-serde-json"] = "rust/serde_json_specimen/main.rs"
    binaries = {profile: work / profile for profile in sources}
    for profile, source in sources.items():
        source = SUITE / source
        binary = binaries[profile]
        if profile == "kova-o3":
            args = [compiler, "build", source, "-O3", f"--link-lib={archive}",
                    f"--global-cache-dir={env['KOVA_CACHE_DIR']}", "-o", binary]
        elif profile == "go":
            args = ["go", "build", "-trimpath", "-o", binary, source]
        elif profile == "rust-release":
            args = ["rustc", "--edition=2024", "-C", "opt-level=3", "-C", "debug-assertions=no",
                    "-o", binary, source]
        elif profile == "rust-serde-json":
            command(["cargo", "build", "--release", "--offline", "--manifest-path",
                     SUITE / "rust/serde_json_specimen/Cargo.toml"], cwd=SUITE, env=env, timeout=300)
            built = SUITE / "rust/serde_json_specimen/target/release/b7-serde-json"
            require(built.is_file(), f"cargo did not produce {built}")
            binary.write_bytes(built.read_bytes())
            binary.chmod(0o755)
            continue
        else:
            args = ["clang", "-std=c17", "-O3", "-Wall", "-Wextra", "-Werror", "-o", binary, source]
        command(args, env=env, timeout=300)
    return binaries


def parse_measurement(workload, count, stdout, stderr, wall_ns):
    fields = stdout.decode().split()
    is_json = workload == "json"
    require(len(fields) == (5 if is_json else 4) and fields[0] == workload,
            f"unexpected {workload} output: {stdout!r}")
    observed = list(map(int, fields[1:-2]))
    if is_json:
        require(0 <= observed[0] <= MASK64, "FNV-1a result is outside uint64")
        checksums = {"fnv1a64": f"{observed[0]:016x}", "numeric_sum": observed[1]}
    else:
        checksums = {"checksum": observed[0]}

    elapsed, allocations = map(int, fields[-2:])
    match = re.search(rb"^\s*(\d+)\s+maximum resident set size\s*$", stderr, re.M)
    require(match and int(match[1]) > 0, f"missing Darwin time(1) Peak RSS: {stderr!r}")
    require(elapsed > 0 and wall_ns > 0 and allocations >= -1, "invalid duration or allocation count")
    return checksums, {
        "wall_ms": wall_ns / 1e6,
        "workload_ms": elapsed / 1e6,
        "records_per_second" if is_json else "ops_per_second": count * 1e9 / elapsed,
        "peak_rss_bytes": int(match[1]),
        "alloc_count": allocations if allocations >= 0 else None,
    }


def measure(binary, workload, count, fixture, env, expected):
    argv = ["/usr/bin/time", "-l", binary, workload, count]
    if workload == "json":
        argv.append(fixture.name)
    start = time.perf_counter_ns()
    stdout, stderr = command(argv, cwd=fixture.parent, env=env)
    checksums, metrics = parse_measurement(workload, count, stdout, stderr,
                                          time.perf_counter_ns() - start)
    require(checksums == expected, f"{binary.name}/{workload}: got {checksums}, expected {expected}")
    if workload in ("unique_inplace", "shared_read") and binary.name in ("c", "rust-release"):
        require(metrics["alloc_count"] == 0, f"{binary.name}/{workload}: unexpected allocation")
    if workload == "fork_write":
        if binary.name in ("c", "rust-release"):
            require(metrics["alloc_count"] == count,
                    f"{binary.name}/{workload}: expected one copy per write")
        elif binary.name == "go":
            require(metrics["alloc_count"] is not None and metrics["alloc_count"] >= count,
                    f"{binary.name}/{workload}: expected at least one allocation per copy")
    return metrics


def profiles_for_workload(binaries, workload):
    if workload == "json":
        return tuple(binaries)
    return tuple(profile for profile in binaries if profile != "rust-serde-json")


def summarize(rounds, checksums):
    summary = {}
    for name, combine in (("median", statistics.median), ("min", min), ("max", max)):
        summary[name] = {}
        for key in rounds[0]:
            values = [row[key] for row in rounds if row[key] is not None]
            summary[name][key] = combine(values) if values else None
    return {**summary, "rounds": rounds, "checksums": checksums}


def report_markdown(report, digest):
    lines = [
        "# B7 JSON and copy-on-write benchmark",
        "",
        "Values are medians. Wall time includes process startup and teardown.",
        "Throughput uses the workload timer. Peak RSS comes from Darwin time(1).",
        "",
        "## Method notes and caveats",
        "",
        "- Kova's fork path uses `Vec.try_owned_with_capacity(1024)` followed by `extend(values)`.",
        "  `std.collections.Vec` has no public owned bulk-copy API: `clone()` is arena-backed,",
        "  copies element by element, and cannot be released once per fork iteration. The owned",
        "  path therefore performs one header allocation, one backing-store allocation, and one",
        "  `push` per element. C uses one `memcpy`, Go clones one slice, and Rust uses",
        "  `Rc::make_mut`. The Kova fork row includes container bookkeeping and an extra allocation;",
        "  it is not a matched raw-copy measurement.",
        "- JSON is an end-to-end workload, not a short-string optimization (SSO) microbenchmark.",
        "  The profiles use different parsers, serializers, and allocation strategies, so their",
        "  timings measure complete JSON implementations and cannot isolate SSO. Kova serialization",
        "  takes the address of decoded short fields, which materializes backing storage for inline",
        "  strings, and it builds intermediate JSON fragments. Allocation-counter scope and overhead",
        "  also vary by profile.",
        "",
    ]
    for workload, profiles in report["metrics"].items():
        size = report["workload_sizes"][workload]
        is_json = workload == "json"
        lines += [
            f"## {workload} ({size:,} {'records' if is_json else 'ops'})",
            "",
            "| Profile | Wall ms | Workload ms | " + ("Records/s" if is_json else "Ops/s")
            + " | Peak RSS bytes | Allocations |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for profile, result in profiles.items():
            row = result["median"]
            rate = row["records_per_second" if is_json else "ops_per_second"]
            allocations = row["alloc_count"]
            count = "—" if allocations is None else f"{allocations:,}"
            lines.append(f"| {LABELS[profile]} | {row['wall_ms']:.3f} | {row['workload_ms']:.3f} "
                         f"| {rate:,.0f} | {row['peak_rss_bytes']:,.0f} | {count} |")
        checksum = ", ".join(f"{key} `{val}`" for key, val in report["verification"][workload].items())
        lines += ["", checksum, ""]
    lines += [
        "## Provenance",
        "",
        "```json",
        json.dumps(report["provenance"], indent=2, allow_nan=False),
        "```",
        "",
        f"Report JSON SHA-256 `{digest}`",
        "",
    ]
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
    raw = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    markdown = report_markdown(report, hashlib.sha256(raw).hexdigest()).encode()
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "results.json"
    md_path = directory / "results.md"
    # Stage on the destination filesystem and keep readers out across both renames.
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".b7-"
    ) as stage:
        stage = Path(stage)
        for destination, data in ((json_path, raw), (md_path, markdown)):
            with (stage / destination.name).open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        backup = stage / "previous.json"
        if json_path.exists():
            os.link(json_path, backup)
        try:
            os.replace(stage / json_path.name, json_path)
            os.replace(stage / md_path.name, md_path)
        except BaseException:
            try:
                markdown_published = md_path.read_bytes() == markdown
            except BaseException:
                markdown_published = False
            if not markdown_published:
                if backup.exists():
                    os.replace(backup, json_path)
                elif json_path.exists():
                    json_path.unlink()
            raise


def verify_sync(directory):
    with report_lock(directory, fcntl.LOCK_SH):
        raw = (directory / "results.json").read_bytes()
        markdown = (directory / "results.md").read_bytes()
    report = json.loads(raw)
    require(isinstance(report, dict) and report.get("schema_version") == "1.0"
            and report.get("suite") == SUITE.name and isinstance(report.get("provenance"), dict),
            "invalid B7 report")
    canonical = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    require(raw == canonical, "results.json is not in canonical deterministic form")
    expected = report_markdown(report, hashlib.sha256(canonical).hexdigest()).encode()
    require(markdown == expected, "results.json and results.md are out of sync")


def run(args):
    require(platform.system() == "Darwin" and platform.machine() == "arm64",
            "B7 requires native macOS arm64 and Darwin time(1)")
    compiler, archive, compact_archive = compiler_paths(args.kova)
    records, operations = (2000, 50000) if args.smoke else (50000, 1000000)
    sizes = {"json": records, **dict.fromkeys(PHASES, operations)}
    with tempfile.TemporaryDirectory(prefix="b7-bench-") as name:
        work = Path(name)
        env = environment(work)
        meta = provenance(args, compiler, archive, compact_archive, env)
        fixture = work / "orders.ndjson"
        write_fixture(fixture, records)
        meta["fixture_sha256"] = sha256(fixture)
        checksums = {"json": json_reference(records), **cow_reference(operations)}
        print("Building Kova, Go, Rust, and C benchmarks", flush=True)
        binaries = build(compiler, archive, work, env, args.serde_json)
        profiles = tuple(binaries)
        metrics = {}
        for workload in WORKLOADS:
            print(f"Measuring {workload}", flush=True)
            workload_profiles = profiles_for_workload(profiles, workload)
            rounds = {profile: [] for profile in workload_profiles}
            for round_index in range(WARMUP + args.rounds):
                # Rotate the order across rounds and run only one timed process at a time.
                offset = round_index % len(workload_profiles)
                for profile in workload_profiles[offset:] + workload_profiles[:offset]:
                    row = measure(binaries[profile], workload, sizes[workload],
                                  fixture, env, checksums[workload])
                    if round_index >= WARMUP:
                        rounds[profile].append(row)
            metrics[workload] = {profile: summarize(rows, checksums[workload])
                                 for profile, rows in rounds.items()}

    report = {
        "schema_version": "1.0",
        "suite": SUITE.name,
        "provenance": meta,
        "workload_sizes": sizes,
        "verification": checksums,
        "metrics": metrics,
    }
    publish_reports(report, args.out_dir)
    return report


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify_sync:
            verify_sync(args.out_dir)
            print(f"Reports are in sync in {args.out_dir}")
        else:
            report = run(args)
            print(f"Exact checksums matched across all four profiles in {args.out_dir}")
            print(json.dumps(report["verification"], indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"B7: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
