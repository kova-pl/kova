#!/usr/bin/env python3
"""Compare cold, warm and private-body-edit kova builds with cache acceleration."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from bench_incremental_monorepo import write_workspace

SCENARIOS = ("cold", "warm", "private-body-edit")
STD_HIT = "std KBM3 bundle hit"
LINK_HIT = "closed link action hit"
PROJECTION_HIT = "unused signature changes cut off"


def build(
    compiler: Path, workspace: Path, output: Path, env: dict[str, str], *args: str
) -> tuple[float, dict[str, int], str]:
    started = time.perf_counter_ns()
    result = subprocess.run(
        [str(compiler), "build", str(workspace), "-o", str(output),
         "--timings", "--format=json", *args],
        env=env, capture_output=True, text=True, check=False,
    )
    wall_ms = (time.perf_counter_ns() - started) / 1_000_000
    if result.returncode:
        raise SystemExit(result.stdout + result.stderr)
    for line in reversed(result.stdout.splitlines()):
        if line.startswith("{"):
            data = json.loads(line)
            if "project_resolve_us" in data:
                return wall_ms, data, result.stderr
    raise SystemExit("the compiler did not emit a timing report")


def trial(
    compiler: Path, directory: Path, packages: int, mode: str, verify: bool
) -> list[float]:
    workspace = directory / "app"
    cache = directory / "global-cache"
    output = directory / ("bench.exe" if os.name == "nt" else "bench")
    files, _ = write_workspace(workspace, packages)
    env = {
        **os.environ,
        "KEEL_CACHE_ACCEL": mode,
        "KEEL_CACHE_DIR": "",
        "KEEL_GLOBAL_CACHE_DIR": str(cache),
        "KEEL_FRONTEND_CACHE": "1",
        "KEEL_CGU_CACHE": "1",
        "KEEL_CGU_COUNT": "4",
        "KEEL_DEBUG_FRONTEND": "1",
    }

    leaf = files[0]
    original = leaf.read_text(encoding="utf-8")
    unused = "cache_accel_unreferenced_scalar"
    original += f"\npub fn {unused}() -> i64 {{ return 5 }}\n"
    leaf.write_text(original, encoding="utf-8")

    cold, _, cold_log = build(compiler, workspace, output, env)
    initial_binary = output.read_bytes() if verify else b""
    output.unlink()
    warm, warm_phases, warm_log = build(compiler, workspace, output, env)
    restored_binary = output.read_bytes() if verify else b""

    needle = "fn p00_secret_bias() -> i64 {\n    return 3"
    if needle not in original:
        raise SystemExit("the private-body edit marker is missing")
    edited_source = original.replace(needle, needle[:-1] + "5", 1)
    leaf.write_text(edited_source, encoding="utf-8")
    edited, edit_phases, edit_log = build(compiler, workspace, output, env)

    if verify:
        if warm_phases["frontend_whole_hits"] != 1 or edit_phases["frontend_patch_hits"] != 1:
            raise SystemExit("expected a warm frontend hit and a private-body patch\n" + warm_log + edit_log)
        if mode == "1":
            if STD_HIT in cold_log or STD_HIT not in warm_log or LINK_HIT not in warm_log:
                raise SystemExit("expected cold publication and warm std/link hits\n" + cold_log + warm_log)
            if initial_binary != restored_binary:
                raise SystemExit("the link cache did not restore the original executable bytes")
            verify_unused(compiler, directory, workspace, output, env, leaf, edited_source, unused)
        elif (cache / "std-kbm3").exists() or any(cache.glob("link-actions-*")):
            raise SystemExit("KEEL_CACHE_ACCEL=0 published accelerated cache entries")

    print(
        f"KEEL_CACHE_ACCEL={mode}  "
        + "  ".join(f"{scenario}={wall:.3f} ms" for scenario, wall in zip(SCENARIOS, (cold, warm, edited)))
        + f"  warm link={warm_phases['lld_link_us'] / 1000:.3f} ms"
        + f"  link hit={'yes' if LINK_HIT in warm_log else 'no'}",
        flush=True,
    )
    return [cold, warm, edited]


def verify_unused(
    compiler: Path, directory: Path, workspace: Path, output: Path, env: dict[str, str],
    leaf: Path, source: str, unused: str,
) -> None:
    leaf.write_text(source.replace(f"fn {unused}() -> i64 {{ return 5 }}",
                                  f"fn {unused}() -> bool {{ return true }}"), encoding="utf-8")
    patched = directory / "patched.kir"
    clean = directory / "clean.kir"
    _, phases, log = build(compiler, workspace, output, env, f"--emit-kir={patched}")
    if phases["frontend_patch_hits"] != 1 or PROJECTION_HIT not in log:
        raise SystemExit("expected unused-signature cutoff\n" + log)
    build(compiler, workspace, output, {**env, "KEEL_FRONTEND_CACHE": "0"}, f"--emit-kir={clean}")
    if patched.read_bytes() != clean.read_bytes():
        raise SystemExit("projected frontend KIR differs from a full rebuild")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, required=True, help="path to kova or keelc")
    parser.add_argument("--packages", type=int, default=20)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--verify", action="store_true", help="also check cache hits and byte-identical KIR")
    args = parser.parse_args()
    if args.packages < 2 or args.repeat < 1:
        parser.error("--packages must be at least 2 and --repeat must be positive")

    compiler = args.keelc.resolve(strict=True)
    results: dict[str, list[list[float]]] = {"0": [], "1": []}
    with tempfile.TemporaryDirectory(prefix="keel-cache-accel-") as temporary:
        for run in range(args.repeat):
            for mode in (("0", "1") if run % 2 == 0 else ("1", "0")):
                directory = Path(temporary) / f"trial-{run}-{mode}"
                results[mode].append(trial(compiler, directory, args.packages, mode, args.verify))
    if args.repeat > 1:
        for mode, runs in results.items():
            medians = (statistics.median(samples) for samples in zip(*runs))
            print(f"KEEL_CACHE_ACCEL={mode} medians  "
                  + "  ".join(f"{scenario}={wall:.3f} ms" for scenario, wall in zip(SCENARIOS, medians)))


if __name__ == "__main__":
    main()
