#!/usr/bin/env python3
# verify_cmd: python3 -B -m unittest tests/tooling/test_bench_053_harnesses.py && git diff --check
"""Compare prebuilt Kova compilers using isolated, balanced workload rounds."""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ("selfhost", "incremental", "stdlib", "lsp_storm")


def common(parser):
    parser.add_argument("--mode", choices=("dry-run", "quick", "full"), default="quick")
    parser.add_argument("--out-json", type=Path)
    parser.add_argument("--out-md", type=Path)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    common(p)
    p.add_argument("--variants", help="CSV of A0..A7 (build/NAME/kova) or explicit names")
    p.add_argument("--variant", action="append", default=[], metavar="NAME=PATH")
    p.add_argument("--order", choices=("abba", "sequential"), default="abba")
    p.add_argument("--workloads", default="all")
    return p


def select(p, value, choices):
    names = list(choices) if value == "all" else value.split(",")
    if not names or len(set(names)) != len(names) or set(names) - set(choices):
        p.error(f"expected distinct names from {', '.join(choices)}")
    return names


def variants(p, args):
    paths = {}
    for pair in args.variant:
        name, _, path = pair.partition("=")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or not path or name in paths:
            p.error("expected unique --variant NAME=PATH")
        paths[name] = Path(path).expanduser().absolute()
    defaults = {f"A{i}": ROOT / "build" / f"A{i}" / "kova" for i in range(8)}
    if args.variants is not None:
        names = select(p, args.variants, {**defaults, **paths})
        if set(paths) - set(names):
            p.error("explicit variant omitted from --variants")
        return {n: paths.get(n, defaults.get(n)) for n in names}
    return paths or defaults


def schedule(names, order, rounds):
    names = list(names)
    if order == "sequential":
        return [name for name in names for _ in range(rounds)]
    return [name for i in range(rounds) for name in (names[::-1] if i % 2 else names)]


def parse_rss(text):
    """BSD time reports bytes. GNU time reports KiB despite the kbytes label."""
    match = re.search(r"(\d+)\s+maximum resident set size", text)
    if match:
        return int(match[1])
    match = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", text)
    if match:
        return int(match[1]) * 1024
    raise ValueError("missing peak RSS in time output")


def output(*cmd):
    try:
        return subprocess.check_output(cmd, cwd=ROOT, stderr=subprocess.DEVNULL,
                                       text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def provenance(paths, reference, dry):
    if sys.platform == "darwin":
        memory = output("sysctl", "-n", "hw.memsize")
    else:
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    binaries = {}
    for name, path in paths.items():
        found = path.is_file() and os.access(path, os.X_OK)
        info = binaries[name] = dict(path=str(path), available=found)
        if found and not dry:
            info["version"] = output(str(path), "--version")
            with path.open("rb") as stream:
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1048576), b""):
                    digest.update(block)
                info["sha256"] = digest.hexdigest()
    version = binaries.get(reference, {}).get("version") or ""
    sha = re.search(r"\b[0-9a-f]{7,40}\b", version)
    return dict(head_sha=output("git", "rev-parse", "HEAD"), baseline_sha=sha[0] if sha else None,
                os=platform.system(), arch=platform.machine(), cpu_count=os.cpu_count(),
                mem_gb=int(memory) / 2**30 if memory else None, binaries=binaries,
                timestamp_utc=datetime.datetime.now(datetime.timezone.utc).isoformat())


class Skipped(Exception):
    """Optional benchmark dependency unavailable."""


class Run:
    """Collect commands and their diagnostics even when a later measurement fails."""
    def __init__(self, binary, directory, mode):
        from bench_v051_build import environment
        self.bin, self.dir = binary, directory
        self.dry, self.full = mode == "dry-run", mode == "full"
        self.env = environment(ROOT, directory, 4)
        self.env.update(LC_ALL="C", PYTHONDONTWRITEBYTECODE="1")
        self.commands = []
        self.samples = {}
        self.details = {}

    def call(self, *args, cwd=None, env=None):
        cmd = list(map(str, args))
        entry = dict(argv=cmd, cwd=str(cwd or self.dir), exit_code=None, stderr="")
        if env:
            entry["env"] = env
        self.commands.append(entry)
        if self.dry:
            # Generated files live under the round directory and do not exist yet.
            missing = []
            if not cmd[0].startswith(str(self.dir)) and not shutil.which(cmd[0]):
                missing.append(cmd[0])
            for arg in cmd[1:]:
                if arg.endswith((".py", ".kova", ".c", ".a")):
                    path = Path(cwd or self.dir) / arg
                    if self.dir not in path.parents and not path.is_file():
                        missing.append(str(path))
            entry["missing"] = missing
            return None, None
        start = time.perf_counter()
        try:
            proc = subprocess.run(cmd, cwd=cwd or self.dir, env={**self.env, **(env or {})},
                                  capture_output=True, timeout=300)
        except subprocess.TimeoutExpired as exc:
            entry["stderr"] = (exc.stderr or b"")[-2000:].decode(errors="replace")
            raise
        elapsed = (time.perf_counter() - start) * 1000
        errors = proc.stderr.decode(errors="replace")
        self.last_stderr = errors
        marker = re.search(r"^.*(?:error\[|error:|fatal:)", errors, re.M)
        excerpt = errors[marker.start():marker.start()+2000] if marker else errors[-2000:]
        entry.update(exit_code=proc.returncode, stderr=excerpt)
        if proc.returncode:
            entry["stdout"] = proc.stdout.decode(errors="replace")[-2000:]
            raise RuntimeError(f"{cmd[0]} exited {proc.returncode}")
        return elapsed, proc.stdout.decode(errors="replace")

    def add(self, key, *values):
        if not self.dry:
            if not values or not all(math.isfinite(v) for v in values):
                raise ValueError(f"invalid samples for {key}")
            self.samples.setdefault(key, []).extend(values)

    def measure(self, name, variant, action):
        row = dict(workload=name, variant=variant, commands=self.commands, details=self.details,
                   samples=self.samples, status="ok", exit_code=None, stderr="")
        try:
            action(self)
            if self.dry:
                missing = sorted({path for cmd in self.commands for path in cmd["missing"]})
                row.update(status="skipped", reason="dry-run", missing=missing)
                if missing:
                    row["reason"] += ", missing " + ", ".join(missing)
            elif not self.samples:
                raise ValueError("no samples returned")
        except Skipped as exc:
            row.update(status="skipped", reason=str(exc))
        except (OSError, ValueError, RuntimeError, LookupError, TypeError,
                ArithmeticError, subprocess.SubprocessError) as exc:
            row.update(status="failed", reason=str(exc))
        if self.commands:
            last = next((c for c in self.commands if c["exit_code"] != 0), self.commands[-1])
            row.update(exit_code=last["exit_code"], stderr=last["stderr"])
        return row


def release(run, selfhost):
    source = "compiler/kova_s1.kova" if selfhost else "benchmarks/compress_native_throughput.kova"
    options = ["--self-link", "--obs=lite"] if selfhost else []
    rsp = run.bin.parent / "keel_backend_libs.rsp"
    if selfhost and rsp.is_file():
        run.env.update(KOVA_BACKEND_RSP=str(rsp), KEEL_BACKEND_RSP=str(rsp))
    run.details["source"] = source
    log = run.dir / "time.txt"
    elapsed, _ = run.call("/usr/bin/time", "-l" if sys.platform == "darwin" else "-v",
                          "-o", log, run.bin, "build", source, *options, "--release",
                          "-o", run.dir / "program", cwd=ROOT)
    if not run.dry:
        if not (run.dir / "program").is_file():
            raise ValueError("compiler produced no executable")
        rss = parse_rss(log.read_text())
        run.add("release_ms", elapsed)
        run.add("peak_rss_bytes", rss)
        run.add("peak_rss_mib", rss / 2**20)
        if not selfhost:
            run.add("programs_per_second", 1000 / elapsed)


def incremental(run):
    from bench_v051_build import fixture
    project = run.dir / "project"
    count = 50 if run.full else 4
    edits = 30 if run.full else 3
    run.details.update(packages=count, edits=edits)
    if not run.dry:
        leaf = fixture(project, count)
        original = leaf.read_text()
    run.call(run.bin, "check", ".", cwd=project)
    for i in range(edits):
        if not run.dry:
            leaf.write_text(original.replace("right: 19", f"right: {20+i}"))
        run.add("check_ms", run.call(run.bin, "check", ".", cwd=project)[0])


def lsp_storm(run):
    # Keep the existing LSP driver's signal alarm in its own main thread.
    script = ("import json,sys; from pathlib import Path; from bench_v051_lsp import sample; "
              "print(json.dumps(sample(sys.argv[1], Path.cwd(), Path(sys.argv[2]), "
              "int(sys.argv[3]), 4)['edits_ms']))")
    edits = 200 if run.full else 20
    run.details.update(edits=edits, server=[str(run.bin), "lsp"])
    stop = threading.Event()
    started = threading.Event()

    def storm():
        while not stop.is_set():
            started.set()
            run.call(run.bin, "build", ROOT / "benchmarks/compress_native_throughput.kova",
                     "--release", "-o", run.dir / "load", env={"KEEL_NO_CACHE": "1"})
            if run.dry:
                break

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        future = pool.submit(storm)
        started.wait()
        try:
            _, data = run.call(sys.executable, "-B", "-c", script, run.bin, run.dir / "lsp",
                               edits, cwd=ROOT, env={"PYTHONPATH": str(ROOT / "scripts")})
        finally:
            stop.set()
            future.result()
    if not run.dry:
        run.add("hover_ms", *json.loads(data))


ACTIONS = dict(selfhost=lambda r: release(r, True), incremental=incremental,
               stdlib=lambda r: release(r, False), lsp_storm=lsp_storm)
# Statistic, comparison, limit. All dogfood targets apply to ratios against A0.
TARGETS = {"release_ms": ("median", "<=", .80), "check_ms": ("p95", "<=", .75),
           "peak_rss_bytes": ("median", "<=", .70), "peak_rss_mib": ("median", "<=", .70),
           "hover_ms": ("p99", "<=", .50), "programs_per_second": ("median", ">=", 1.20)}


def summarize(rows, reference, targets):
    groups = {}
    for row in rows:
        if row["status"] == "ok":
            for metric, values in row["samples"].items():
                key = (row["workload"], metric, row["variant"])
                groups.setdefault(key, []).extend(values)
    result = []
    for (work, key, name), values in groups.items():
        stat, op, limit = targets.get(key, ("median", None, None))
        stats = distribution(values)
        base = groups.get((work, key, reference))
        divisor = distribution(base)[stat] if base else None
        ratio = stats[stat] / divisor if divisor else None
        verdict = "warn"
        if op and ratio is not None and name != reference:
            passed = ratio <= limit if op == "<=" else ratio >= limit
            verdict = "pass" if passed else "fail"
        if name == reference:
            verdict = "reference"
        result.append(dict(workload=work, metric=key, variant=name, samples=values, **stats,
                           statistic=stat, ratio=ratio, target=f"{op}{limit}x" if op else None,
                           verdict=verdict))
    return result


def distribution(values):
    ordered = sorted(values)
    return dict(median=statistics.median(values), p95=ordered[math.ceil(.95*len(values))-1],
                p99=ordered[math.ceil(.99*len(values))-1])


def markdown(report):
    p = report["provenance"]
    lines = [f"# {report['suite']}", "", f"{p['timestamp_utc']} · {p['os']} {p['arch']} · "
             f"`{p['head_sha']}` · {report['mode']}", "",
             report.get("scope", "Stdlib throughput counts release builds of the compression benchmark."),
             f"Ratios use {report['reference']} as the denominator. Percentiles use nearest rank.",
             "A warning means the target or comparison is unavailable. Failed runs are excluded.",
             "", *[f"- {name} — `{info['path']}`" for name, info in p["binaries"].items()],
             "", "| Workload | Variant | Metric | n | Median | p95 | p99 | Ratio | Target | Verdict |",
             "|---|---|---|---:|---:|---:|---:|---:|---|---|"]
    for m in report["metrics"]:
        ratio = "—" if m["ratio"] is None else f"{m['ratio']:.4f}× ({m['statistic']})"
        lines.append(f"| {m['workload']} | {m['variant']} | {m['metric']} | {len(m['samples'])} "
                     f"| {m['median']:.6g} | {m['p95']:.6g} | {m['p99']:.6g} | {ratio} "
                     f"| {m['target'] or '—'} | {m['verdict']} |")
    lines.extend(["", "## Execution order", ""])
    for r in report["runs"]:
        lines.append(f"- {r['variant']} / {r['workload']} — {r['status']} {r.get('reason', '')}".rstrip())
    return "\n".join(lines) + "\n"


def execute(args, title, paths, reference, actions, rounds, targets, adjust=None):
    if args.out_json and args.out_md and args.out_json.resolve() == args.out_md.resolve():
        raise SystemExit("--out-json and --out-md need distinct paths")
    report = dict(schema_version=1, suite=title, mode=args.mode, reference=reference,
                  provenance=provenance(paths, reference, args.mode == "dry-run"),
                  order=args.order, rounds=rounds, runs=[])
    for work, action in actions.items():
        for name in schedule(paths, args.order, rounds):
            with tempfile.TemporaryDirectory(prefix="kova-bench-") as tmp:
                run = Run(paths[name], Path(tmp), args.mode)
                row = run.measure(work, name, action)
                if not report["provenance"]["binaries"][name]["available"] and run.dry:
                    row["reason"] += ", compiler unavailable"
                report["runs"].append(row)
    report["workloads"] = list(actions)
    report["metrics"] = summarize(report["runs"], reference, targets)
    if adjust:
        adjust(report)
    for path in (args.out_json, args.out_md):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.out_json:
        args.out_json.write_text(payload, encoding="utf-8")
    elif not args.out_md:
        print(payload, end="")
    if args.out_md:
        args.out_md.write_text(markdown(report), encoding="utf-8")
    return int(any(row["status"] == "failed" for row in report["runs"]))


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    paths = variants(p, args)
    actions = {w: ACTIONS[w] for w in select(p, args.workloads, WORKLOADS)}
    return execute(args, "Stage 4 compiler dogfood", paths, "A0", actions,
                   8 if args.mode == "full" else 2, TARGETS)


if __name__ == "__main__":
    sys.exit(main())
