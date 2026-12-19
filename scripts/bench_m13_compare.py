#!/usr/bin/env python3
"""Rotate Kova and Cargo builds on identical M12 workload shapes.

python3 scripts/bench_m13_compare.py build/compare --m12 build/kova-m12 --m13 build/kova-stage3
python3 scripts/bench_m13_compare.py build/trace --cases C --profiles release --trace \
    --versions m13,m13j1,rust,rust8,rust1,mod --rounds 5

Use a new output directory. The first round is warm-up. Each measured sequence
uses new project caches with the host filesystem warm. The three samples are a
first build, an unchanged build and a private edit in the last library. Every
executable is run outside the measured interval. CPU is summed over descendants
reaped by the build. The optional macOS 2 ms tree RSS samples can double-count
shared pages. Cargo's job limits and Kova's CGU limits control different work.
"""

from __future__ import annotations

import argparse
import ctypes as ct
import hashlib
import json
import os
import platform
import re
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bench_m13_workload import CASES, expected_output, generate, private_edit

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ("m12", "m13", "m12j1", "m13j1", "rust", "rust1", "rust8", "mod")
PHASES = ("first", "noop", "private")


def choose(value, allowed):
    items = value.split(",")
    if not set(items).issubset(allowed) or len(set(items)) != len(items):
        raise argparse.ArgumentTypeError("choose distinct values from " + ", ".join(allowed))
    return items


def tool(name):
    """Prefer direct binaries over rustup launchers when rustup is active."""
    if name in os.environ:
        path = shutil.which(os.environ[name])
    else:
        path = shutil.which(name.lower())
        if shutil.which("rustup"):
            which = subprocess.run(["rustup", "which", name.lower()], capture_output=True, text=True)
            if not which.returncode:
                path = which.stdout.strip()
    if not path:
        raise FileNotFoundError(name)
    return str(Path(path).absolute())


def environment():
    # No registry packages, user flags, target overrides or compiler wrappers.
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("KEEL_", "KOVA_", "CARGO_", "RUSTFLAGS", "RUSTC_"))}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cpu_ms():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000


def resident(lib, pid, seen):
    if pid <= 0 or pid in seen:
        return 0
    seen.add(pid)
    info = (ct.c_uint64 * 64)()
    # PROC_PIDTASKINFO starts with virtual size and resident size.
    if lib.proc_pidinfo(pid, 4, 0, info, ct.sizeof(info)) < 16:
        return 0
    children = (ct.c_int * 256)()
    n = lib.proc_listchildpids(pid, children, ct.sizeof(children))
    return info[1] + sum(resident(lib, child, seen) for child in children[:max(0, n)])


def measure(command, workspace, env, lib, trace, kova):
    peak = processes = 0
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        start_cpu = cpu_ms()
        start = time.monotonic()
        with subprocess.Popen(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr) as proc:
            while proc.poll() is None:
                if time.monotonic() - start > 240:
                    proc.kill()
                    raise TimeoutError(command)
                if lib is not None:
                    seen = set()
                    peak = max(peak, resident(lib, proc.pid, seen))
                    processes = max(processes, len(seen))
                time.sleep(0.002)
        row = dict(wall_ms=round((time.monotonic() - start) * 1000, 2),
                   cpu_ms=round(cpu_ms() - start_cpu, 2))
        if lib is not None:
            row.update(peak_MiB=round(peak / 1048576, 2), max_procs=processes)
        stdout.seek(0)
        stderr.seek(0)
        output = stdout.read() + b"\n" + stderr.read()
        if proc.returncode:
            raise RuntimeError(f"{command} failed: {output[-2000:].decode(errors='replace')}")
        if trace:
            rows = [json.loads(line) for line in output.splitlines() if line.startswith(b"{")]
            if kova:
                # Capture/forms are nested in frontend. Target includes codegen/link.
                row["pir_us"] = {
                    phase.decode(): int(us) for phase, us in
                    re.findall(rb"^kova pir timing (\w+) us=(\d+)", output, re.MULTILINE)
                }
                [row["timings"]] = [r for r in rows if "project_resolve_us" in r]
            else:
                artifacts = [r for r in rows if r.get("reason") == "compiler-artifact"]
                row["built"] = sorted(r["target"]["name"] for r in artifacts if not r["fresh"])
                row["fresh"] = sorted(r["target"]["name"] for r in artifacts if r["fresh"])
        return row


def sequence(workspace, case, profile, version, tools, lib, trace):
    kova = version.startswith("m1")
    layout = "kova" if kova else "mod" if version == "mod" else "rust"
    leaf = generate(workspace, case, layout)
    env = environment()
    if kova:
        env.update(KEEL_GLOBAL_CACHE_DIR=str(workspace / "global"),
                   KEEL_LOCAL_CACHE_DIR=str(workspace / "local"),
                   KEEL_BRIDGE_WORKER_CACHE_DIR=str(workspace / "bridge"))
        if version.endswith("j1"):
            env["KEEL_CGU_JOBS"] = "1"
        binary = workspace / "app"
        command = [tools[version[:3]], "build", ".",
                   "--release" if profile == "release" else "--opt=0", "-o", binary]
        if trace:
            env["KOVA_PIR_TIMINGS"] = "1"
            command.extend(["--timings", "--format=json"])
    else:
        env.update(RUSTC=tools["rustc"], CARGO_HOME=str(workspace / "cargo-home"))
        binary = workspace / "target" / profile / "app"
        command = [tools["cargo"], "build", "--offline"]
        if profile == "release":
            command.append("--release")
        if version in ("rust1", "rust8"):
            command.append("-j" + version[-1])
        if trace:
            command.append("--message-format=json")
    results = []
    for phase in PHASES:
        if phase == "private":
            private_edit(leaf)
        row = measure(command, workspace, env, lib, trace, kova)
        actual = subprocess.check_output([binary], cwd=workspace, env=env, timeout=30).strip()
        expected = expected_output(case) + (2 if phase == "private" else 0)
        if actual != str(expected).encode():
            raise ValueError(f"{version} {case} {phase} expected {expected}, got {actual!r}")
        row["bytes"] = binary.stat().st_size
        results.append(row)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("output", type=Path)
    parser.add_argument("--m12", type=Path, default=ROOT / "build/kova-m12")
    parser.add_argument("--m13", type=Path, default=ROOT / "build/kova-stage3")
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--cases", type=lambda s: choose(s, CASES), default="A,C")
    parser.add_argument("--profiles", type=lambda s: choose(s, ("debug", "release")), default="debug,release")
    parser.add_argument("--versions", type=lambda s: choose(s, VERSIONS), default="m12,m13,rust")
    parser.add_argument("--trace", action="store_true")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if sys.platform == "darwin":
        # Match bootstrap stack headroom on macOS.
        stack = 32 * 1024 * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        if 0 < soft < stack and (hard == resource.RLIM_INFINITY or hard >= stack):
            resource.setrlimit(resource.RLIMIT_STACK, (stack, hard))
    lib = None
    if sys.platform == "darwin":
        lib = ct.CDLL("libproc.dylib")
        lib.proc_pidinfo.argtypes = [ct.c_int, ct.c_int, ct.c_uint64, ct.c_void_p, ct.c_int]
    pairs = [(case, profile) for case in args.cases for profile in args.profiles]
    tools = {}
    meta = dict(platform=platform.platform(), cpus=os.cpu_count(), versions=args.versions,
                pairs=pairs, phases=PHASES, rounds=args.rounds, trace=args.trace,
                runner_sha256=digest(Path(__file__)),
                generator_sha256=digest(Path(__file__).with_name("bench_m13_workload.py")))
    for name in ("m12", "m13"):
        if any(version.startswith(name) for version in args.versions):
            path = getattr(args, name).resolve(strict=True)
            tools[name] = path
            meta[name] = [str(path), digest(path)]
    if any(not v.startswith("m1") for v in args.versions):
        for name in ("cargo", "rustc"):
            tools[name] = tool(name.upper())
            meta[name] = subprocess.check_output([tools[name], "-vV"], text=True).strip()
    args.output.mkdir(parents=True)
    (args.output / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    data = {}
    with (args.output / "rows.jsonl").open("x") as raw:
        for i in range(args.rounds + 1):
            index = i % len(args.versions)
            order = args.versions[index:] + args.versions[:index]
            if (i // len(order)) % 2:
                order.reverse()
            for case, profile in pairs if i % 2 else reversed(pairs):
                for version in order:
                    key = ".".join((case, profile, version))
                    with tempfile.TemporaryDirectory(prefix="m13-") as tmp:
                        rows = sequence(Path(tmp).resolve(), case, profile, version, tools, lib, args.trace)
                    print(json.dumps([i, key, rows]), file=raw, flush=True)
                    if i:
                        data.setdefault(key, []).append(rows)
            print("round", i, flush=True)
    summary = {}
    for key, samples in sorted(data.items()):
        metrics = [k for k, v in samples[0][0].items() if isinstance(v, (float, int))]
        summary[key] = {m: [round(statistics.median(s[i][m] for s in samples), 2)
                            for i in range(len(PHASES))] for m in metrics}
        print(key, summary[key]["wall_ms"], summary[key]["cpu_ms"])
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
