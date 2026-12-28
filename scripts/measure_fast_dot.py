#!/usr/bin/env python3
"""Measure grouped and sequential dot products using the same Kova buffers."""

import argparse
import json
import math
import os
from pathlib import Path
import platform
import statistics
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/cli/fixtures/fast_dot_measure.kova"
LENGTHS = (3, 4, 7, 64, 1024, 4096, 65536)


def as_float(bits):
    return struct.unpack(">d", struct.pack(">Q", bits & ((1 << 64) - 1)))[0]


def describe(value):
    if math.isnan(value):
        return "nan"
    if math.isinf(value):
        return "-infinity" if value < 0 else "infinity"
    return value


def parse_output(stdout, compiler_version, target):
    lines = stdout.splitlines()
    if len(lines) != 2 * len(LENGTHS) * 7 * 10:
        raise ValueError(f"unexpected fixture output: {len(lines)} lines")
    values = [int(line) for line in lines]
    rows = [values[i:i + 10] for i in range(0, len(values), 10)]
    result = []
    for dataset in range(2):
        for length in LENGTHS:
            samples = [row for row in rows if row[0] == dataset and row[1] == length]
            if len(samples) != 7:
                raise ValueError(f"missing samples for {dataset=} {length=}")
            iterations = samples[0][2]
            if iterations <= 0 or any(row[2] != iterations or row[3] <= 0 or row[4] <= 0 for row in samples):
                raise ValueError("invalid timing sample")
            if any(row[7:10] != samples[0][7:10] for row in samples):
                raise ValueError("reference changed between samples")
            grouped_bits, actual_bits, sequential_bits = samples[0][7:10]
            references = {
                "grouped": (grouped_bits, as_float(grouped_bits)),
                "sequential": (sequential_bits, as_float(sequential_bits)),
            }
            observed = {
                "grouped": (actual_bits, as_float(actual_bits)),
                "sequential": (sequential_bits, as_float(sequential_bits)),
            }
            for implementation, column, checksum_column in (("grouped", 3, 5), ("sequential", 4, 6)):
                observed_bits, actual = observed[implementation]
                reference_bits, reference = references[implementation]
                if not ((math.isnan(actual) and math.isnan(reference)) or observed_bits == reference_bits):
                    raise ValueError(f"{implementation} reference mismatch for {dataset=} {length=}")
                if math.isfinite(actual) and math.isfinite(reference):
                    absolute = describe(abs(actual - reference))
                    relative = describe(abs(actual - reference) / abs(reference)) if reference != 0 else None
                else:
                    absolute = relative = None
                timings = [row[column] for row in samples]
                median = statistics.median(timings)
                result.append({
                    "seed": 2040, "compiler_version": compiler_version,
                    "target": target, "backend": "llvm", "optimization": "release",
                    "dataset": "finite" if dataset == 0 else "cancellation",
                    "implementation": implementation, "length": length,
                    "iterations": iterations, "samples_ns": timings, "median_ns": median,
                    "elements_per_second": length * iterations * 1_000_000_000 / median,
                    "checksum": [describe(as_float(row[checksum_column])) for row in samples],
                    "grouped_reference_bits": f"{grouped_bits & ((1 << 64) - 1):016x}",
                    "actual_bits": f"{observed_bits & ((1 << 64) - 1):016x}",
                    "sequential_reference": describe(references["sequential"][1]),
                    "absolute_error": absolute, "relative_error": relative,
                })
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova-bin", required=True, type=Path)
    parser.add_argument("--json", required=True, type=Path)
    args = parser.parse_args()
    binary = args.kova_bin.resolve()
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
    version = subprocess.run([str(binary), "--version"], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    target = f"{platform.machine()}-{platform.system().lower()}"
    with tempfile.TemporaryDirectory(prefix="kov2040-measure-") as directory:
        executable = Path(directory) / "fast-dot"
        build = subprocess.run(
            [str(binary), "build", str(FIXTURE), "--backend=llvm", "--release", "-o", str(executable)],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
        )
        if build.returncode:
            raise RuntimeError("compiler build failed:\n" + "\n".join((build.stdout + build.stderr).splitlines()[-80:]))
        measured = subprocess.run([str(executable)], cwd=ROOT, env=env, capture_output=True,
                                  text=True, check=True, timeout=300)
    results = parse_output(measured.stdout, version, target)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(results, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"wrote {len(results)} measurements to {args.json}")


if __name__ == "__main__":
    main()
