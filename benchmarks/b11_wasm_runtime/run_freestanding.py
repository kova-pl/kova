#!/usr/bin/env python3
"""Compare freestanding wasm32 Kova and Rust artifacts with ABBA timing."""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmark_discipline import (  # noqa: E402
    MIN_PAIRED_RUNS,
    abba_schedule,
    paired_status,
    verify_stdout_sha256,
)


SUITE = Path(__file__).resolve().parent
HOST = SUITE / "host_v8.mjs"
TARGET = "wasm32-unknown-unknown"
PROFILES = ("kova", "rust")
FULL_ITERATIONS = 100_000
SMOKE_ITERATIONS = 2_000


def run_capture(args: list[str], *, cwd: Path, timeout: int = 300) -> str:
    try:
        completed = subprocess.run(
            [str(arg) for arg in args], cwd=cwd, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"timed out after {timeout}s: {' '.join(map(str, args))}") from error
    if completed.returncode:
        raise ValueError(
            f"{' '.join(map(str, args))} exited {completed.returncode}\n"
            f"{completed.stdout[-2000:]}{completed.stderr[-6000:]}"
        )
    return completed.stdout


def compiler_path(requested: Path | None) -> Path:
    candidates = [requested] if requested else []
    if not requested:
        candidates.extend((SUITE.parents[1] / "build/kova", SUITE.parents[1] / "build/macos-arm64-release/kova"))
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("kova not found, pass --kova or set up build/kova")


def build_artifacts(kova: Path, work: Path) -> dict[str, Path]:
    artifacts = {
        "kova": work / "kova-freestanding.wasm",
        "rust": work / "rust-freestanding.wasm",
    }
    run_capture(
        [kova, "build", SUITE / "keel" / "compute.kova", f"--target={TARGET}",
         "--wasm-chunks=single", "-O3", "-o", artifacts["kova"]], cwd=work,
    )
    run_capture(
        ["rustc", "--target", TARGET, "-C", "opt-level=3", "-C", "strip=symbols",
         "--crate-type=cdylib", "-C", "panic=abort", "-C", "link-arg=--no-entry",
         SUITE / "rust" / "compute.rs", "-o", artifacts["rust"]], cwd=work,
    )
    for profile, artifact in artifacts.items():
        if not artifact.is_file() or artifact.stat().st_size == 0:
            raise ValueError(f"{profile} did not produce a wasm artifact")
    return artifacts


def wasm_result(path: Path, iterations: int) -> tuple[str, float, list]:
    output = run_capture(
        ["node", HOST, "--mode", "wasm-run", "--module", path,
         "--export", "compute", "--iterations", str(iterations), "--rounds", "1"],
        cwd=SUITE,
    )
    report = json.loads(output)
    imports = report.get("imports")
    if imports != []:
        raise ValueError(f"{path.name} imports host functions: {imports}")
    sample = report.get("samples", [None])[0]
    if not isinstance(sample, dict) or "value" not in sample:
        raise ValueError(f"{path.name} did not return a workload value")
    stdout = run_capture(
        ["node", HOST, "--mode", "wasm-run", "--module", path,
         "--export", "compute", "--iterations", str(iterations), "--rounds", "1",
         "--stdout-only", "true"],
        cwd=SUITE,
    )
    digest = verify_stdout_sha256(stdout)
    if stdout.strip() != str(sample["value"]):
        raise ValueError(f"{path.name} stdout does not match the measured result")
    return digest, float(sample["execution_ms"]), imports


def measure(artifacts: dict[str, Path], pairs: int, iterations: int) -> dict:
    schedule = abba_schedule(*PROFILES, pairs)
    durations = {profile: [] for profile in PROFILES}
    digests: dict[str, str] = {}
    order = []
    for profile in schedule:
        digest, elapsed, _ = wasm_result(artifacts[profile], iterations)
        if profile in digests and digests[profile] != digest:
            raise ValueError(f"{profile} stdout SHA-256 changed between paired runs")
        digests[profile] = digest
        durations[profile].append(elapsed)
        order.append(profile)
    if digests["kova"] != digests["rust"]:
        raise ValueError("Kova and Rust stdout SHA-256 digests differ")
    return {
        "schedule": order,
        "paired_runs": pairs,
        "discipline": paired_status(pairs),
        "profiles": {
            profile: {
                "median_execution_ms": statistics.median(values),
                "execution_ms": values,
                "stdout_sha256": digests[profile],
            }
            for profile, values in durations.items()
        },
    }


def size_rows(artifacts: dict[str, Path]) -> list[dict]:
    rows = []
    for family, path in artifacts.items():
        data = path.read_bytes()
        rows.append({
            "family": family,
            "raw_bytes": len(data),
            "gzip_bytes": len(gzip.compress(data, compresslevel=9, mtime=0)),
            "path": path.name,
        })
    return rows


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path)
    parser.add_argument("--pairs", type=int, default=MIN_PAIRED_RUNS)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--out", type=Path, default=SUITE / "freestanding-results.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.pairs < 1:
        raise ValueError("--pairs must be positive")
    iterations = SMOKE_ITERATIONS if args.smoke else FULL_ITERATIONS
    with tempfile.TemporaryDirectory(prefix="b11-freestanding-") as directory:
        artifacts = build_artifacts(compiler_path(args.kova), Path(directory))
        report = {
            "schema_version": "1.0",
            "suite": "b11_wasm_freestanding",
            "target": TARGET,
            "iterations": iterations,
            "size_ratchet": size_rows(artifacts),
            "execution": measure(artifacts, args.pairs, iterations),
        }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(args.out)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as error:
        print(f"b11 freestanding benchmark failed: {error}", file=sys.stderr)
        raise SystemExit(1)
