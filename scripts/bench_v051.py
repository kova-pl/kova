#!/usr/bin/env python3
"""Alternating M10 native builds and LSP edits. Exit 2 requests regression review."""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import sys
import tempfile
from pathlib import Path

from bench_cgu_count import output_digest
from bench_v051_build import sequence
from bench_v051_lsp import sample

SIDES = ("baseline", "candidate")


def p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if len(values) >= 30 else None


def summary(rows):
    peaks = [row["peak_rss_mib"] for row in rows]
    if "edits_ms" in rows[0]:
        times = [ms for row in rows for ms in row["edits_ms"]]
        phases = {}
    else:
        times = [row["wall_ms"] for row in rows]
        groups = [row["timings"] for row in rows]
        # Do not turn absent phase counters into measurements of zero.
        phases = {key: statistics.median(group[key] for group in groups)
                  for key in sorted(set.intersection(*(set(group) for group in groups)))
                  if all(type(group[key]) in (int, float) for group in groups)}
    return dict(samples=len(times), median_ms=statistics.median(times), p95_ms=p95(times),
                median_peak_mib=statistics.median(peaks), max_peak_mib=max(peaks),
                phase_medians=phases)


def compare(case, left, right):
    reasons = []
    before, after = left["median_ms"], right["median_ms"]
    if case.endswith(".private"):
        if after > before + (1.0 if before < 20 else before * 0.05):
            reasons.append("private_edit")
    elif case.endswith(".cold") and after > before + before * 0.10:
        reasons.append("cold_build")
    if right["median_peak_mib"] > left["median_peak_mib"] + left["median_peak_mib"] * 0.10:
        reasons.append("peak_rss")
    if left["p95_ms"] is not None and right["p95_ms"] > left["p95_ms"] + left["p95_ms"] * 0.15:
        reasons.append("p95")
    return reasons


def review(runs):
    groups = {}
    for pair in runs:
        for case in pair["baseline"]:
            left, right = (pair[key][case] for key in SIDES)
            if left.get("source_hash") != right.get("source_hash"):
                raise ValueError(f"different inputs for {case}")
            group = groups.setdefault(case, {key: [] for key in SIDES})
            for side in SIDES:
                group[side].append(pair[side][case])
    table = {}
    for case, group in groups.items():
        left, right = (summary(group[key]) for key in SIDES)
        reasons = compare(case, left, right)
        table[case] = dict(baseline=left, candidate=right, review=reasons)
        print(f"{case:20} {left['median_ms']:9.2f} -> {right['median_ms']:9.2f} ms   {', '.join(reasons)}")
    return table


def run(compiler, root, directory, args):
    rows = {}
    for profile in ("check", "debug", "release"):
        result = sequence(compiler, root, directory / profile, args.packages, profile, args.jobs)
        rows.update({f"{profile}.{phase}": row for phase, row in result.items()})
    rows["lsp"] = sample(compiler, root, directory / "lsp", args.edits, args.jobs)
    return rows


def save(path, result):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(result, indent=2) + "\n")
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--baseline-root", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--packages", type=int, default=4)
    parser.add_argument("--edits", type=int, default=30)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true", help="One unscored pair without warmup")
    args = parser.parse_args()
    if not args.smoke and args.rounds < 10:
        parser.error("use 10+ rounds or --smoke")
    if args.packages < 2 or args.jobs < 1 or args.edits < 30:
        parser.error("requires 2+ packages, positive jobs and 30+ edits")
    if sys.platform not in ("darwin", "linux"):
        parser.error("RSS sampling supports macOS and Linux")
    runs = 1 if args.smoke else args.rounds
    inputs = {side: (getattr(args, side).resolve(strict=True),
                     getattr(args, side + "_root").resolve(strict=True)) for side in SIDES}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = dict(complete=False, host=platform.platform(), cpu_count=os.cpu_count(),
                  packages=args.packages, rounds=runs, jobs=args.jobs, edits=args.edits,
                  smoke=args.smoke, samples=[], tools={})
    for side, (compiler, root) in inputs.items():
        if not (root / "std").is_dir():
            parser.error(f"missing std directory in {root}")
        libs = [compiler, *(compiler.parent / name for name in (
            "libkeel_rt.a", "libkeel_rt_compact.a", "libkova_rt_core.a", "libkeel_crypto_rt.a"))]
        result["tools"][side] = dict(root=str(root), compiler=str(compiler),
                                     sha256={f.name: output_digest(f) for f in libs if f.is_file()})
    save(args.output, result)
    for i in range(0 if args.smoke else -1, runs):
        pair = {}
        for side in (SIDES if i % 2 == 0 else reversed(SIDES)):
            print(f"Round {i + 1}/{runs} {side}", flush=True)
            with tempfile.TemporaryDirectory(prefix="kova-m10-") as workspace:
                pair[side] = run(*inputs[side], Path(workspace).resolve(), args)
        if i == -1:
            result["warmup"] = pair
        else:
            result["samples"].append(pair)
        save(args.output, result)
    result["summary"] = review(result["samples"])
    regressions = any(row["review"] for row in result["summary"].values())
    result["status"] = "unscored" if args.smoke else "review" if regressions else "pass"
    result["complete"] = True
    save(args.output, result)
    print(f"{result['status']} {args.output}")
    return 2 if result["status"] == "review" else 0


if __name__ == "__main__":
    raise SystemExit(main())
