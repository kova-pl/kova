#!/usr/bin/env python3
"""Compare native O0 kova builds across KEEL_CGU_COUNT settings."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


CGU_JOBS = 2


def parse_counts(value):
    try:
        counts = [int(part) for part in value.split(",")]
    except ValueError as error:
        raise argparse.ArgumentTypeError("use comma-separated integers, for example 2,4,8") from error
    if any(count < 1 for count in counts) or len(set(counts)) != len(counts):
        raise argparse.ArgumentTypeError("CGU counts must be unique positive integers")
    return counts


def run_build(command, output, cwd, env):
    # Remove the executable and sidecars while keeping a warm run's caches.
    if output.parent.exists():
        shutil.rmtree(output.parent)
    output.parent.mkdir()
    started = time.perf_counter()
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True,
                            errors="replace", check=False)
    return result, time.perf_counter() - started


def output_digest(output):
    digest = hashlib.sha256()
    with output.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def benchmark(compiler, source, counts, mode, work):
    cwd = source if source.is_dir() else source.parent
    cache = work / "cache"
    output = work / "out" / ("program.exe" if os.name == "nt" else "program")
    command = [compiler, "build", source, "--opt=0", "-o", output]
    env = {
        **os.environ,
        "KEEL_CACHE_DIR": "",
        "KEEL_GLOBAL_CACHE_DIR": (cache / "global").as_posix(),
        "KEEL_LOCAL_CACHE_DIR": (cache / "local").as_posix(),
        "KEEL_NO_CACHE": "0",
        "KEEL_CACHE_ACCEL": "1",
        "KEEL_FRONTEND_CACHE": "1",
        "KEEL_CGU_CACHE": "1",
        "KEEL_NOOP_FASTPATH": "0",
        "KEEL_CGU_JOBS": str(CGU_JOBS),
    }
    runs = []
    for count in counts:
        if cache.exists():
            shutil.rmtree(cache)
        env["KEEL_CGU_COUNT"] = str(count)
        phase = "warmup" if mode == "warm" else "measurement"
        result, seconds = run_build(command, output, cwd, env)
        if mode == "warm" and result.returncode == 0 and output.is_file():
            phase = "measurement"
            result, seconds = run_build(command, output, cwd, env)
        sha256 = output_digest(output) if result.returncode == 0 and output.is_file() else None
        runs.append({"cgu_count": count, "phase": phase, "wall_seconds": seconds,
                     "exit_status": result.returncode, "sha256": sha256})
        print(f"KEEL_CGU_COUNT={count} {phase} {seconds:.3f}s "
              f"exit={result.returncode} sha256={sha256 or 'unavailable'}", flush=True)
        if sha256 is None:
            print(result.stdout + result.stderr or "Compiler produced no output executable.", file=sys.stderr)
    return runs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, help="kova executable or command on PATH")
    parser.add_argument("--source", type=Path, required=True, help="Keel entry file or project directory")
    parser.add_argument("--counts", type=parse_counts, default="2,4,8")
    parser.add_argument("--mode", choices=("cold", "warm"), default="cold",
                        help="cold uses empty caches per count, warm primes each count once")
    parser.add_argument("--json-out", type=Path, help="write timings, statuses, hashes and parity here")
    args = parser.parse_args()

    compiler = Path(shutil.which(args.compiler) or args.compiler).resolve()
    if not compiler.is_file():
        parser.error(f"compiler does not exist: {compiler}")
    source = args.source.resolve()
    if not source.is_file() and not source.is_dir():
        parser.error(f"source does not exist: {source}")

    print(f"mode={args.mode} opt=0 KEEL_CGU_JOBS={CGU_JOBS}", flush=True)
    with tempfile.TemporaryDirectory(prefix="keel-cgu-bench-") as directory:
        runs = benchmark(compiler, source, args.counts, args.mode, Path(directory).resolve())
    hashes = {run["sha256"] for run in runs}
    parity = None if None in hashes else len(hashes) == 1
    print(f"SHA-256 parity: {'unavailable' if parity is None else 'yes' if parity else 'no'}")
    if args.json_out:
        report = {"compiler": str(compiler), "source": str(source), "mode": args.mode,
                  "opt_level": 0, "cgu_jobs": CGU_JOBS, "sha256_parity": parity, "runs": runs}
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(parity is None)


if __name__ == "__main__":
    sys.exit(main())
