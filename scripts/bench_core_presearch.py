#!/usr/bin/env python3
"""Compare two macOS arm64 kova builds on isolated multi-package workloads."""

import argparse
import ctypes
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import tempfile
import time

from bench_incremental_monorepo import write_workspace


MIB = 1024 * 1024
RUSAGE_INFO_V2 = 2


def run(command, cwd, env):
    # Keep the process waitable until its Darwin disk-write counter has been
    # read. wait4 then provides ru_maxrss, in bytes on Darwin.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
        start = time.perf_counter_ns()
        process = subprocess.Popen(command, cwd=cwd, env=env, stdout=output, stderr=error)
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        wall_ms = (time.perf_counter_ns() - start) / 1_000_000
        usage = (ctypes.c_uint64 * 20)()
        status = PROC_RUSAGE(process.pid, RUSAGE_INFO_V2, ctypes.byref(usage))
        _, exit_status, resources = os.wait4(process.pid, 0)
        process.returncode = os.waitstatus_to_exitcode(exit_status)
        output.seek(0)
        error.seek(0)
        stdout = output.read().decode()
        stderr = error.read().decode()
    if process.returncode:
        raise RuntimeError(f"command exited {process.returncode}\n{stdout}\n{stderr}")
    if status:
        raise OSError(ctypes.get_errno(), "proc_pid_rusage")
    phases = {}
    for line in stdout.splitlines():
        if line.startswith("{"):
            row = json.loads(line)
            if "cgu_hits" in row or "cgu_cache" in row:
                phases = row
    return {"wall_ms": wall_ms, "peak_rss_mib": resources.ru_maxrss / MIB,
            "disk_writes_mib": usage[19] / MIB, "phases": phases}


def exercise(compiler, root, base, count, release, testing=False):
    workspace = base / "workspace"
    packages, _ = write_workspace(workspace, count)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(KEEL_SOURCE_ROOT=str(root), KEEL_STD_DIR=str(root / "std"),
               KEEL_CACHE_DIR=str(base / "local-cache"),
               KEEL_GLOBAL_CACHE_DIR=str(base / "global-cache"),
               KEEL_BRIDGE_WORKER_CACHE_DIR=str(base.parent / "bridge-worker"))
    if testing:
        main = workspace / "src/main.keel"
        main.write_text(main.read_text() + '\n@test\nfn bench_smoke() { assert_eq(1, 1) }\n')
        return {"test": run([compiler, "test", "."], workspace, env)}
    command = [compiler, "build", ".", "-o", "program", "--timings", "--format=json"]
    if release:
        command.append("--release")
    rows = {phase: run(command, workspace, env) for phase in ("cold", "warm")}
    leaf = packages[-1]
    source = leaf.read_text()
    edit = source.replace("    return 3\n", "    return 5\n", 1)
    if source == edit:
        raise RuntimeError("private-body edit did not match the fixture")
    leaf.write_text(edit)
    rows["edit"] = run(command, workspace, env)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--baseline-root", required=True, type=Path)
    parser.add_argument("--candidate-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("this benchmark requires macOS arm64")
    if args.repeat <= 0:
        parser.error("--repeat must be positive")
    variants = [("baseline", args.baseline.resolve(), args.baseline_root.resolve()),
                ("candidate", args.candidate.resolve(), args.candidate_root.resolve())]
    samples = {}
    with tempfile.TemporaryDirectory(prefix="kova-core-presearch-") as tmp:
        base = Path(tmp).resolve()
        for repeat in range(args.repeat):
            ordered = variants if repeat % 2 == 0 else reversed(variants)
            for revision, compiler, root in ordered:
                for count, release, testing in ((20, True, False), (50, True, False),
                                                (20, False, False), (20, False, True)):
                    group = f"{count}-pkg-{'test' if testing else 'release' if release else 'debug'}"
                    rows = exercise(compiler, root, base / f"{repeat}-{revision}-{group}", count, release, testing)
                    for phase, row in rows.items():
                        samples.setdefault(group, {}).setdefault(phase, {}).setdefault(revision, []).append(row)
                    print(f"{revision} {group} repetition {repeat + 1}", flush=True)
    metrics = ("wall_ms", "peak_rss_mib", "disk_writes_mib")
    medians = {
        group: {phase: {revision: {metric: statistics.median(row[metric] for row in rows) for metric in metrics}
                        for revision, rows in variants.items()} for phase, variants in phases.items()}
        for group, phases in samples.items()
    }
    args.output.write_text(json.dumps({"medians": medians, "samples": samples}, indent=2) + "\n")


if __name__ == "__main__":
    if platform.system() == "Darwin":
        PROC_RUSAGE = ctypes.CDLL(None, use_errno=True).proc_pid_rusage
        PROC_RUSAGE.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        PROC_RUSAGE.restype = ctypes.c_int
    main()
