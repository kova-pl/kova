# verify_cmd: python3 -B -m unittest benchmarks/vt_scale/test_abba.py benchmarks/vt_scale/tests/test_vt_scale.py benchmarks/vt_scale/tests/test_capacity.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
"""Unit tests for the VT-Next-4 paired ABBA harness."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import abba
import abba_report
import run as vt_run

_FAKE_RUNNER_SOURCE = """#!__PYTHON__
import os
import sys

mode = __MODE__
case = os.environ.get("VT_CASE", "S1")
n = int(os.environ.get("VT_N", "1"))
policy = os.environ.get("VT_POLICY", "default")

if mode == "fail":
    print("synthetic stdout")
    print("synthetic failure", file=sys.stderr)
    raise SystemExit(3)

if case == "W1":
    a, b = 1, 0
    for _ in range(512):
        a = 17 * a % 1000003
        b = (17 * b + 3) % 1000003
    checksum = sum((a * i + b) % 1000003 for i in range(1, n + 1))
else:
    checksum = n * (n + 1) // 2

if mode == "bad_checksum":
    checksum += 1

elapsed = 10000
if case == "S1":
    extra = [0]
elif case == "S2":
    extra = [100]
elif case == "W1":
    extra = [0]
elif case == "M1":
    extra = [500, 0]
elif case == "C1":
    extra = [0, 100]
elif case == "E1":
    extra = [n, (n + 3) // 4]
elif case == "P1":
    multiplier = {"default": 0, "custom": 1, "batch": 2}[policy]
    extra = [n * multiplier]
else:
    extra = []

print("result " + " ".join(str(value) for value in [elapsed, n, checksum, *extra]))
if case in ("L1", "M1", "M2", "T1", "E1", "C1"):
    for _ in range(n):
        print(1)
"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _verification(case: str, submitted: int) -> dict:
    checksum = abba_report.expected_checksum(case, submitted)
    return {
        "submitted": submitted,
        "completed": submitted,
        "checksum": checksum,
        "valid": True,
        "failures": 0,
        "sha256": _sha(f"{submitted} {checksum}\n"),
    }


def _metrics(submitted: int, elapsed: int, rss: int, cpu: int = 1000) -> dict:
    return {
        "elapsed_ns": elapsed,
        "peak_rss_bytes": rss,
        "operations_per_second": submitted * 1e9 / elapsed,
        "cpu_ns": cpu,
    }


def _run(
    sequence: int,
    revision: str,
    phase: str,
    *,
    size: int,
    case: str = "S1",
    block: int | None = None,
    slot: int | None = None,
    warmup_index: int | None = None,
    elapsed: int = 1000,
    rss: int = 100_000_000,
    cpu: int = 1000,
) -> dict:
    return {
        "sequence": sequence,
        "revision": revision,
        "phase": phase,
        "block": block,
        "slot": slot,
        "warmup_index": warmup_index,
        "size": size if phase == "measured" and block is None else None,
        "status": "measured",
        "exit_status": 0,
        "checksum_valid": True,
        "verification": _verification(case, size),
        "metrics": _metrics(size, elapsed, rss, cpu),
        "stdout_sha256": "a" * 64,
        "stderr_sha256": "b" * 64,
    }


def _revision_manifest(label: str) -> dict:
    return {
        "label": label,
        "compiler": f"/tmp/{label}/kova",
        "compiler_sha256": "d" * 64,
        "compiler_sha256_verified": "d" * 64,
        "std": f"/tmp/{label}/std",
        "version": "kova test",
        "build_flags": ["-O3"],
        "link_args": ["/tmp/runtime.a"],
        "runtime_archives": {"/tmp/runtime.a": "e" * 64},
        "source_revision": "1" * 40,
        "source_dirty": False,
    }


def _host() -> dict:
    return {
        "os": "test-os",
        "arch": "arm64",
        "cpu": "test-cpu",
        "logical_cpus": 8,
        "physical_cpus": 8,
        "affinity": [0, 1, 2, 3, 4, 5, 6, 7],
        "memory_bytes": 16 * 1024**3,
        "address_space_limit": -1,
        "fd_limit": 4096,
        "rss_method": "wait4 child ru_maxrss bytes",
        "python": "3.12-test",
    }


def _marginal() -> dict:
    sizes = [10000, 50000]
    expected_peak = {
        "A": [40_000_000.0, 160_000_000.0],
        "B": [30_000_000.0, 130_000_000.0],
    }
    runs = []
    revision_data = {}
    sequence = 0
    for revision in ("A", "B"):
        revision_data[revision] = {
            "status": "measured",
            "points": [],
            "marginal": [],
            "linear": None,
        }
    for index, size in enumerate(sizes):
        for revision in ("A", "B"):
            runs.append(
                _run(
                    sequence,
                    revision,
                    "measured",
                    size=size,
                    case="S2",
                    elapsed=500,
                    rss=expected_peak[revision][index],
                    cpu=500,
                )
            )
            revision_data[revision]["points"].append(
                {
                    "size": size,
                    "run_indices": [sequence],
                    "peak_rss_bytes": expected_peak[revision][index],
                }
            )
            sequence += 1
    for revision in ("A", "B"):
        summary = abba_report.summarize_marginal(
            sizes,
            [point["peak_rss_bytes"] for point in revision_data[revision]["points"]],
        )
        revision_data[revision]["marginal"] = summary["pairs"]
        revision_data[revision]["linear"] = {
            key: summary[key]
            for key in (
                "slope_bytes_per_task",
                "b_marginal_bytes_per_task",
                "fixed_bytes_intercept",
                "r_squared",
            )
        }
    baseline_slope = revision_data["A"]["linear"]["b_marginal_bytes_per_task"]
    candidate_slope = revision_data["B"]["linear"]["b_marginal_bytes_per_task"]
    return {
        "method": "wait4_peak_rss_pairwise_slope",
        "formula": abba_report.MARGINAL_FORMULA,
        "workers": 4,
        "sizes": sizes,
        "samples_per_size": 1,
        "runs": runs,
        "revisions": revision_data,
        "comparison": {
            "A_bytes_per_task": baseline_slope,
            "B_bytes_per_task": candidate_slope,
            "candidate_over_baseline": candidate_slope / baseline_slope,
        },
    }


def _measured_case(spec: abba.WorkloadSpec, *, blocks_count: int = 2) -> dict:
    configuration = copy.deepcopy(spec.configuration)
    expected_size = configuration["size"] * configuration["requests"]
    runs = []
    blocks = []
    sequence = 0
    for block_index in range(blocks_count):
        a_elapsed = [1000 + block_index * 200, 1120 + block_index * 200]
        b_elapsed = [800 + block_index * 200, 860 + block_index * 200]
        times = [a_elapsed[0], b_elapsed[0], b_elapsed[1], a_elapsed[1]]
        rss = [200_000_000, 180_000_000, 182_000_000, 202_000_000]
        cpu = [1000, 900, 920, 1010]
        start = len(runs)
        for slot, revision in enumerate(abba_report.ABBA_ORDER):
            run = _run(
                sequence,
                revision,
                "measured",
                size=expected_size,
                case=spec.case,
                block=block_index,
                slot=slot,
                elapsed=times[slot],
                rss=rss[slot],
                cpu=cpu[slot],
            )
            if spec.case == "P1":
                run["metrics"]["policy_calls"] = (
                    expected_size
                    * abba_report.POLICY_MULTIPLIER[configuration["policy"]]
                )
            runs.append(run)
            sequence += 1
        block_runs = runs[start : start + 4]
        a_runs = [block_runs[0], block_runs[3]]
        b_runs = [block_runs[1], block_runs[2]]
        metric_names = set.intersection(
            *(set(run["metrics"]) for run in block_runs)
        )
        ratios = {}
        for metric in sorted(metric_names):
            a_values = [run["metrics"][metric] for run in a_runs]
            b_values = [run["metrics"][metric] for run in b_runs]
            if all(
                type(value) in (int, float)
                and math.isfinite(value)
                and value > 0
                for value in a_values + b_values
            ):
                ratios[metric] = abba_report.paired_block_ratio(
                    a_values, b_values
                )
        blocks.append(
            {
                "block": block_index,
                "complete": True,
                "a_run_indices": [start, start + 3],
                "b_run_indices": [start + 1, start + 2],
                "ratios": ratios,
            }
        )
    metrics = {}
    for metric in sorted(blocks[0]["ratios"]):
        ratios = [block["ratios"][metric] for block in blocks]
        metrics[metric] = {
            "direction": abba_report.METRIC_DIRECTIONS.get(metric, "neutral"),
            "median_paired_ratio": abba_report.median_paired_ratio(ratios),
            "ci95": abba_report.bootstrap_ci(ratios, resamples=200, seed=7),
            "ratios": ratios,
        }
    return {
        "id": spec.id,
        "case": spec.case,
        "configuration": configuration,
        "provider": spec.provider,
        "status": "measured",
        "revisions": {
            revision: {
                "status": "measured",
                "provider_present": True,
                "build": {
                    "status": "ok",
                    "command": ["kova", "build"],
                },
                "binary_sha256": "c" * 64,
                "source": f"fake/{spec.case}",
            }
            for revision in ("A", "B")
        },
        "runs": runs,
        "blocks": blocks,
        "statistics": {
            "complete_blocks": blocks_count,
            "expected_blocks": blocks_count,
            "minimum_complete_blocks": 10,
            "minimum_met": blocks_count >= 10,
            "metrics": metrics,
        },
    }


def _base_report(matrix: str = "smoke") -> dict:
    specs = abba.matrix_specs(matrix)
    workloads = [
        {
            "id": spec.id,
            "case": spec.case,
            "configuration": copy.deepcopy(spec.configuration),
            "provider": spec.provider,
        }
        for spec in specs
    ]
    return {
        "schema": "vt-perf-abba-v1",
        "schema_version": 1,
        "suite": "vt_next_4_abba",
        "status": "complete",
        "generated_utc": "2026-12-30T00:00:00Z",
        "harness": {"revision": "2" * 40, "dirty": False},
        "host": _host(),
        "manifest": {
            "schema": "vt-perf-abba-v1",
            "matrix": matrix,
            "revisions": {
                "A": _revision_manifest("0.5.1"),
                "B": _revision_manifest("0.5.2"),
            },
            "execution": {
                "order": ["A", "B", "B", "A"],
                "blocks": 2,
                "warmup_per_revision": 0,
                "concurrent_benchmarks": 1,
                "paired_seeds": True,
                "fresh_process_per_sample": True,
                "missing_workload": "fail",
                "unsupported_workload": "classify",
            },
            "statistics": {
                "unit": "paired_block",
                "estimator": "median_paired_ratio",
                "confidence_interval": "bootstrap_95",
                "minimum_complete_blocks": 10,
                "bootstrap_resamples": 200,
                "bootstrap_seed": 7,
            },
            "workloads": workloads,
        },
        "tools": {
            "cc": {
                "path": "/usr/bin/cc",
                "version": "cc test",
                "sha256": "f" * 64,
                "flags": ["-O3"],
            },
            "launcher": {
                "path": "/tmp/measure_exec",
                "sha256": "a" * 64,
                "source_sha256": "b" * 64,
            },
        },
        "cases": [_measured_case(spec, blocks_count=2) for spec in specs],
        "marginal": _marginal(),
        "failures": [],
    }


def _feature_report() -> dict:
    report = _base_report()
    t1_index = next(
        index
        for index, workload in enumerate(report["manifest"]["workloads"])
        if workload["id"] == "T1"
    )
    workload = report["manifest"]["workloads"][t1_index]
    configuration = copy.deepcopy(workload["configuration"])
    runs = []
    blocks = []
    sequence = 0
    for block_index in range(2):
        start = len(runs)
        for offset, slot in enumerate((1, 2)):
            runs.append(
                _run(
                    sequence,
                    "B",
                    "measured",
                    size=configuration["size"],
                    case="T1",
                    block=block_index,
                    slot=slot,
                    elapsed=700 + offset * 20,
                    rss=120_000_000,
                    cpu=500,
                )
            )
            sequence += 1
        blocks.append(
            {
                "block": block_index,
                "complete": False,
                "a_run_indices": [],
                "b_run_indices": [start, start + 1],
                "ratios": None,
                "reason": "feature_unavailable on 0.5.1 baseline",
            }
        )
    report["cases"][t1_index] = {
        "id": "T1",
        "case": "T1",
        "configuration": configuration,
        "provider": "rt_sched_tpc.c",
        "status": "feature_unavailable",
        "reason": "A: feature_unavailable (rt_sched_tpc.c); B: measured",
        "revisions": {
            "A": {
                "status": "feature_unavailable",
                "provider_present": False,
                "reason": "provider missing: rt_sched_tpc.c",
                "build": {
                    "status": "not_run",
                    "command": [],
                    "reason": "provider missing: rt_sched_tpc.c",
                },
            },
            "B": {
                "status": "measured",
                "provider_present": True,
                "build": {"status": "ok", "command": ["kova", "build"]},
                "binary_sha256": "c" * 64,
                "source": "workloads/shard_compare.kova",
            },
        },
        "runs": runs,
        "blocks": blocks,
        "statistics": None,
    }
    return report


def _failed_report() -> dict:
    report = _base_report()
    case = report["cases"][0]
    block = case["blocks"][1]
    failed_index = block["b_run_indices"][0]
    run = case["runs"][failed_index]
    run.update(
        status="failed",
        exit_status=3,
        checksum_valid=False,
        verification=None,
        metrics=None,
        reason="synthetic candidate failure",
        stdout_tail="failed output",
        stderr_tail="boom",
    )
    block.update(
        complete=False,
        ratios=None,
        reason="candidate B failed; block preserved",
    )
    case.update(status="failed", statistics=None, reason="candidate B failed")
    case["revisions"]["B"].update(
        status="failed", reason="synthetic candidate failure"
    )
    report["failures"] = [
        {
            "source": "matrix",
            "case": case["id"],
            "revision": "B",
            "phase": "measured",
            "sequence": run["sequence"],
            "block": run["block"],
            "slot": run["slot"],
            "size": None,
            "exit_status": run["exit_status"],
            "reason": run["reason"],
        }
    ]
    report["status"] = "failed"
    return report


def _write_fake_script(path: Path, mode: str = "ok") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    source = _FAKE_RUNNER_SOURCE.replace("__PYTHON__", sys.executable).replace(
        "__MODE__", repr(mode)
    )
    path.write_text(source, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def _fake_revisions(
    root: Path,
    *,
    providers_a: tuple[str, ...] = (),
    providers_b: tuple[str, ...] = (),
) -> dict[str, dict]:
    revisions = {}
    for name, providers in (("A", providers_a), ("B", providers_b)):
        revision_root = root / name
        std = revision_root / "std"
        std.mkdir(parents=True, exist_ok=True)
        native = revision_root / "runtime" / "native"
        native.mkdir(parents=True, exist_ok=True)
        for provider in providers:
            (native / provider).write_text("", encoding="utf-8")
        compiler = revision_root / "kova"
        compiler.write_text(f"fake-compiler-{name}\n", encoding="utf-8")
        compiler.chmod(0o755)
        compiler_sha = _sha(compiler.read_text(encoding="utf-8"))
        revisions[name] = {
            "label": name,
            "compiler": str(compiler),
            "compiler_sha256": compiler_sha,
            "compiler_sha256_verified": compiler_sha,
            "std": str(std),
            "version": "fake kova",
            "build_flags": ["-O3"],
            "link_args": ["fake.a"],
            "runtime_archives": {"fake.a": "e" * 64},
            "source_revision": "1" * 40,
            "source_dirty": False,
        }
    return revisions


def _fake_compile_factory(modes: dict[tuple[str, str], str] | None = None):
    modes = modes or {}

    def compile_workload(
        revision_name,
        revision,
        spec,
        scratch,
        tools,
        cache,
        *,
        timeout=300,
    ):
        mode = modes.get((revision_name, spec.case), "ok")
        if mode == "build_fail":
            return {
                "status": "failed",
                "command": ["false"],
                "source": f"fake/{spec.case}",
                "binary": None,
                "binary_sha256": None,
                "reason": f"synthetic {revision_name} build failure",
            }
        binary = _write_fake_script(
            Path(scratch) / revision_name / f"{spec.case}.py", mode
        )
        return {
            "status": "ok",
            "command": [str(binary)],
            "source": f"fake/{spec.case}",
            "binary": binary,
            "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "reason": None,
        }

    return compile_workload


def _test_cli_args(output_dir: Path, **overrides) -> list[str]:
    values = {
        "--baseline-compiler": "/tmp/fake-a/kova",
        "--baseline-std": "/tmp/fake-a/std",
        "--baseline-label": "0.5.1",
        "--candidate-compiler": "/tmp/fake-b/kova",
        "--candidate-std": "/tmp/fake-b/std",
        "--candidate-label": "0.5.2",
        "--matrix": "smoke",
        "--blocks": "2",
        "--warmups": "0",
        "--order": "ABBA",
        "--output-dir": str(output_dir),
        "--marginal-sizes": "10,20",
        "--marginal-samples": "1",
        "--bootstrap-resamples": "100",
        "--bootstrap-seed": "7",
        "--timeout": "30",
    }
    values.update(overrides)
    arguments = []
    for key, value in values.items():
        arguments.extend([key, value])
    return arguments


class StatisticsTests(unittest.TestCase):
    def test_strict_abba_and_balanced_schedules(self):
        self.assertEqual(abba_report.block_order("ABBA"), ("A", "B", "B", "A"))
        with self.assertRaises(ValueError):
            abba_report.block_order("BAAB")
        self.assertEqual(abba_report.balanced_schedule(0), [])
        self.assertEqual(abba_report.balanced_schedule(1), ["A", "B"])
        self.assertEqual(
            abba_report.balanced_schedule(2), ["A", "B", "B", "A"]
        )
        self.assertEqual(
            abba_report.balanced_schedule(3),
            ["A", "B", "B", "A", "A", "B"],
        )

    def test_log_space_paired_ratio(self):
        ratio = abba_report.paired_block_ratio([1, 3], [2, 4])
        self.assertAlmostEqual(ratio, math.sqrt(8 / 3))
        self.assertAlmostEqual(
            abba_report.paired_block_ratio([2, 4], [1, 3]),
            1 / ratio,
        )
        for baseline, candidate in (
            ([], [1]),
            ([1], []),
            ([0], [1]),
            ([1], [-1]),
            ([math.nan], [1]),
            ([math.inf], [1]),
        ):
            with self.subTest(baseline=baseline, candidate=candidate):
                with self.assertRaises(ValueError):
                    abba_report.paired_block_ratio(baseline, candidate)

    def test_median_and_bootstrap_ci(self):
        self.assertEqual(abba_report.median_paired_ratio([0.5, 2, 1]), 1)
        ratios = [0.6, 0.9, 1.1, 1.4, 2.0]
        first = abba_report.bootstrap_ci(ratios, resamples=400, seed=42)
        second = abba_report.bootstrap_ci(ratios, resamples=400, seed=42)
        self.assertEqual(first, second)
        self.assertEqual(first["confidence"], 0.95)
        self.assertEqual(first["method"], "percentile_bootstrap")
        self.assertLessEqual(first["low"], abba_report.median_paired_ratio(ratios))
        self.assertGreaterEqual(
            first["high"], abba_report.median_paired_ratio(ratios)
        )
        collapsed = abba_report.bootstrap_ci([1.2] * 6, resamples=50, seed=1)
        self.assertEqual((collapsed["low"], collapsed["high"]), (1.2, 1.2))
        for ratios_arg, kwargs in (
            ([], {}),
            ([0], {}),
            ([1], {"confidence": 1}),
            ([1], {"resamples": 0}),
        ):
            with self.subTest(ratios=ratios_arg, kwargs=kwargs):
                with self.assertRaises(ValueError):
                    abba_report.bootstrap_ci(ratios_arg, **kwargs)

    def test_marginal_memory_formula_and_linear_fit(self):
        pair = abba_report.marginal_pair(
            10000, 40_000_000, 50000, 160_000_000
        )
        self.assertEqual(pair["delta_tasks"], 40000)
        self.assertEqual(pair["delta_bytes"], 120_000_000)
        self.assertEqual(pair["b_marginal_bytes_per_task"], 3000)
        self.assertEqual(pair["formula"], "(M(N2) - M(N1)) / (N2 - N1)")
        sizes = [10000, 50000, 100000, 1000000]
        fixed = 10_000_000
        rss = [fixed + 3000 * size for size in sizes]
        summary = abba_report.summarize_marginal(sizes, rss)
        self.assertEqual(
            [item["b_marginal_bytes_per_task"] for item in summary["pairs"]],
            [3000, 3000, 3000],
        )
        self.assertEqual(summary["b_marginal_bytes_per_task"], 3000)
        self.assertEqual(summary["fixed_bytes_intercept"], fixed)
        self.assertEqual(summary["r_squared"], 1.0)
        noisy = abba_report.summarize_marginal(
            [10, 20, 30], [1000, 1250, 1550]
        )
        self.assertEqual(
            [item["b_marginal_bytes_per_task"] for item in noisy["pairs"]],
            [25.0, 30.0],
        )
        self.assertAlmostEqual(noisy["fixed_bytes_intercept"], 716.6666666667)
        negative = abba_report.marginal_pair(10, 2000, 20, 1500)
        self.assertEqual(negative["b_marginal_bytes_per_task"], -50.0)
        for sizes_arg, rss_arg in (
            ([10], [100]),
            ([10, 10], [100, 200]),
            ([20, 10], [100, 200]),
            ([10, 20], [100]),
            ([0, 10], [100, 200]),
            ([10, 20], [-1, 200]),
        ):
            with self.subTest(sizes=sizes_arg, rss=rss_arg):
                with self.assertRaises(ValueError):
                    abba_report.summarize_marginal(sizes_arg, rss_arg)

    def test_full_matrix_has_fifteen_configurations(self):
        specs = abba.matrix_specs("full")
        self.assertEqual(len(specs), 15)
        self.assertEqual(
            [spec.id for spec in specs],
            [
                "S1-100000",
                "S1-1000000",
                "S2-100000",
                "S2-1000000",
                "W1-1w",
                "W1-2w",
                "W1-4w",
                "W1-8w",
                "M1",
                "M2",
                "L1",
                "T1",
                "E1",
                "C1",
                "P1",
            ],
        )
        self.assertEqual(abba.default_blocks("full"), 10)
        self.assertEqual(abba.default_blocks("smoke"), 2)
        self.assertEqual(abba.default_blocks("medium"), 4)
        smoke_p1 = next(
            spec for spec in abba.matrix_specs("smoke") if spec.id == "P1"
        )
        self.assertEqual(smoke_p1.configuration["size"], 32768)


class ReportValidationTests(unittest.TestCase):
    def test_valid_report_and_writer_round_trip(self):
        report = abba_report.validate_report(_base_report())
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            json_path, md_path = abba_report.write_report(report, output)
            self.assertEqual(json_path.name, "abba-report.json")
            self.assertEqual(md_path.name, "abba-report.md")
            json_bytes = json_path.read_bytes()
            md_bytes = md_path.read_bytes()
            self.assertNotIn(b"\r", json_bytes)
            self.assertNotIn(b"\r", md_bytes)
            loaded = json.loads(json_bytes)
            abba_report.validate_report(loaded)
            markdown = md_bytes.decode("utf-8")
            self.assertIn("# VT-Next-4 Paired ABBA Report", markdown)
            self.assertIn("## Marginal Task Footprint", markdown)
            self.assertIn("B_marginal", markdown)
            self.assertIn("feature_unavailable", markdown)

    def test_schema_rejects_missing_and_corrupt_fields(self):
        report = _base_report()
        abba_report.validate_report(report)
        for key in ("schema", "manifest", "host", "cases", "marginal"):
            corrupt = copy.deepcopy(report)
            del corrupt[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["manifest"]["execution"]["order"] = ["B", "A", "A", "B"]
        with self.assertRaisesRegex(ValueError, "ABBA order"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["host"]["cpu"] = ""
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["manifest"]["revisions"]["A"]["compiler_sha256"] = "xyz"
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["data"] = "extra"
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)

    def test_rejects_partial_matrix(self):
        full = _base_report("full")
        self.assertEqual(len(full["manifest"]["workloads"]), 15)
        partial = copy.deepcopy(full)
        partial["manifest"]["workloads"].pop()
        partial["cases"].pop()
        with self.assertRaisesRegex(ValueError, "matrix"):
            abba_report.validate_report(partial)

        smoke = _base_report()
        changed_id = copy.deepcopy(smoke)
        changed_id["manifest"]["workloads"][0]["id"] = "S1-wrong"
        with self.assertRaisesRegex(ValueError, "matrix"):
            abba_report.validate_report(changed_id)
        changed_config = copy.deepcopy(smoke)
        changed_config["manifest"]["workloads"][0]["configuration"]["size"] = 1024
        with self.assertRaisesRegex(ValueError, "matrix"):
            abba_report.validate_report(changed_config)
        changed_provider = copy.deepcopy(smoke)
        t1_index = next(
            index
            for index, item in enumerate(changed_provider["manifest"]["workloads"])
            if item["id"] == "T1"
        )
        changed_provider["manifest"]["workloads"][t1_index]["provider"] = "fake.c"
        with self.assertRaisesRegex(ValueError, "matrix"):
            abba_report.validate_report(changed_provider)
        changed_matrix = copy.deepcopy(smoke)
        changed_matrix["manifest"]["matrix"] = "medium"
        with self.assertRaisesRegex(ValueError, "matrix"):
            abba_report.validate_report(changed_matrix)

    def test_rejects_reordered_abba_runs(self):
        report = _base_report()
        case = report["cases"][0]
        runs = case["runs"]
        runs[:4] = [runs[0], runs[3], runs[1], runs[2]]
        for sequence, run in enumerate(runs):
            run["sequence"] = sequence
        block = case["blocks"][0]
        block["a_run_indices"] = [0, 1]
        block["b_run_indices"] = [2, 3]
        with self.assertRaisesRegex(ValueError, "chronological ABBA"):
            abba_report.validate_report(report)

    def test_recomputes_block_ratio_statistics_and_bootstrap(self):
        report = _base_report()
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["blocks"][0]["ratios"]["elapsed_ns"] *= 1.05
        with self.assertRaisesRegex(ValueError, "value mismatch"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["statistics"]["metrics"]["elapsed_ns"][
            "median_paired_ratio"
        ] *= 1.05
        with self.assertRaisesRegex(ValueError, "median"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["statistics"]["metrics"]["elapsed_ns"]["ci95"][
            "low"
        ] *= 1.05
        with self.assertRaisesRegex(ValueError, "ci95"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["statistics"]["minimum_met"] = True
        with self.assertRaisesRegex(ValueError, "minimum_met"):
            abba_report.validate_report(corrupt)

    def test_recomputes_verification_and_checksum(self):
        corrupt = _base_report()
        corrupt["cases"][0]["runs"][0]["verification"]["checksum"] += 1
        with self.assertRaisesRegex(ValueError, "digest"):
            abba_report.validate_report(corrupt)
        corrupt = _base_report()
        corrupt["cases"][0]["runs"][0]["verification"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "digest"):
            abba_report.validate_report(corrupt)
        corrupt = _base_report()
        corrupt["cases"][0]["runs"][0]["metrics"]["peak_rss_bytes"] = 50_000_000
        corrupt["cases"][0]["blocks"][0]["ratios"]["peak_rss_bytes"] *= 1.01
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)

    def test_preserves_failures_and_unfavorable_blocks(self):
        unfavorable = copy.deepcopy(_base_report())
        case = unfavorable["cases"][0]
        for index in case["blocks"][1]["b_run_indices"]:
            case["runs"][index]["metrics"]["elapsed_ns"] = 2000
            case["runs"][index]["metrics"]["operations_per_second"] = 512e9 / 2000
        block_runs = [
            case["runs"][index]
            for index in case["blocks"][1]["a_run_indices"]
            + case["blocks"][1]["b_run_indices"]
        ]
        a_runs = [run for run in block_runs if run["revision"] == "A"]
        b_runs = [run for run in block_runs if run["revision"] == "B"]
        case["blocks"][1]["ratios"] = {
            metric: abba_report.paired_block_ratio(
                [run["metrics"][metric] for run in a_runs],
                [run["metrics"][metric] for run in b_runs],
            )
            for metric in case["blocks"][1]["ratios"]
        }
        for metric, stat in case["statistics"]["metrics"].items():
            ratios = [block["ratios"][metric] for block in case["blocks"]]
            stat["ratios"] = ratios
            stat["median_paired_ratio"] = abba_report.median_paired_ratio(ratios)
            stat["ci95"] = abba_report.bootstrap_ci(
                ratios, resamples=200, seed=7
            )
        abba_report.validate_report(unfavorable)
        self.assertGreater(
            unfavorable["cases"][0]["statistics"]["metrics"]["elapsed_ns"][
                "ratios"
            ][1],
            1,
        )
        failed = abba_report.validate_report(_failed_report())
        case = failed["cases"][0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(case["status"], "failed")
        self.assertTrue(case["blocks"][0]["complete"])
        self.assertIsNotNone(case["blocks"][0]["ratios"])
        self.assertFalse(case["blocks"][1]["complete"])
        self.assertEqual(
            [run["status"] for run in case["runs"]].count("failed"), 1
        )
        markdown = abba_report.render_markdown(failed)
        self.assertIn("| 1/2 | — | — | — |", markdown)
        dropped = copy.deepcopy(failed)
        dropped["failures"] = []
        dropped["status"] = "complete"
        with self.assertRaisesRegex(ValueError, "failure not preserved|preserved"):
            abba_report.validate_report(dropped)

    def test_feature_unavailable_is_distinct_from_measured(self):
        report = abba_report.validate_report(_feature_report())
        t1_index = next(
            index
            for index, item in enumerate(report["cases"])
            if item["id"] == "T1"
        )
        case = report["cases"][t1_index]
        self.assertEqual(case["status"], "feature_unavailable")
        self.assertEqual(case["revisions"]["A"]["status"], "feature_unavailable")
        self.assertEqual(case["revisions"]["B"]["status"], "measured")
        self.assertIsNone(case["statistics"])
        self.assertEqual(len(case["blocks"]), 2)
        self.assertTrue(all(not block["complete"] for block in case["blocks"]))
        self.assertEqual(len(case["runs"]), 4)
        self.assertTrue(all(run["status"] == "measured" for run in case["runs"]))
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["status"], "complete")
        corrupt = copy.deepcopy(report)
        corrupt["cases"][t1_index]["revisions"]["A"]["provider_present"] = True
        with self.assertRaisesRegex(ValueError, "provider"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        s1_index = next(
            index
            for index, item in enumerate(corrupt["cases"])
            if item["case"] == "S1"
        )
        corrupt["cases"][s1_index]["status"] = "feature_unavailable"
        corrupt["cases"][s1_index]["statistics"] = None
        corrupt["cases"][s1_index]["reason"] = "core workload unavailable"
        with self.assertRaisesRegex(ValueError, "core workload"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][t1_index]["blocks"][0]["complete"] = True
        corrupt["cases"][t1_index]["blocks"][0]["ratios"] = {"elapsed_ns": 1.0}
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)

    def test_candidate_feature_unavailable_requires_hard_failure(self):
        original = _feature_report()
        t1_index = next(
            index
            for index, item in enumerate(original["cases"])
            if item["id"] == "T1"
        )
        complete = copy.deepcopy(original)
        case = complete["cases"][t1_index]
        case["revisions"]["A"] = copy.deepcopy(case["revisions"]["B"])
        case["revisions"]["B"] = copy.deepcopy(
            original["cases"][t1_index]["revisions"]["A"]
        )
        case["reason"] = "B: feature_unavailable (rt_sched_tpc.c); A: measured"
        for run in case["runs"]:
            run["revision"] = "A"
            run["slot"] = 0 if run["slot"] == 1 else 3
        for block in case["blocks"]:
            block["a_run_indices"] = block["b_run_indices"]
            block["b_run_indices"] = []
            block["reason"] = "feature_unavailable on 0.5.2 candidate"
        with self.assertRaisesRegex(ValueError, "candidate feature_unavailable"):
            abba_report.validate_report(complete)

        hard_failure = copy.deepcopy(complete)
        case = hard_failure["cases"][t1_index]
        case["status"] = "failed"
        case["reason"] = "candidate lost feature support: provider missing: rt_sched_tpc.c"
        case["revisions"]["A"] = {
            "status": "failed",
            "provider_present": True,
            "reason": "not executed: candidate feature_unavailable",
            "build": {"status": "ok", "command": ["kova", "build"]},
            "binary_sha256": "c" * 64,
            "source": "workloads/shard_compare.kova",
        }
        case["runs"] = []
        for block in case["blocks"]:
            block["a_run_indices"] = []
            block["b_run_indices"] = []
            block["reason"] = "candidate feature_unavailable: rt_sched_tpc.c"
        hard_failure["failures"] = [
            {
                "source": "matrix",
                "case": case["id"],
                "revision": "B",
                "phase": "preflight",
                "sequence": None,
                "block": None,
                "slot": None,
                "size": None,
                "exit_status": None,
                "reason": case["reason"],
            }
        ]
        hard_failure["status"] = "failed"
        validated = abba_report.validate_report(hard_failure)
        self.assertEqual(validated["status"], "failed")

        still_complete = copy.deepcopy(hard_failure)
        still_complete["status"] = "complete"
        with self.assertRaisesRegex(ValueError, "overall status"):
            abba_report.validate_report(still_complete)

    def test_marginal_schema_recomputes_formula(self):
        report = _base_report()
        abba_report.validate_report(report)
        corrupt = copy.deepcopy(report)
        corrupt["marginal"]["revisions"]["A"]["marginal"][0][
            "b_marginal_bytes_per_task"
        ] += 1
        with self.assertRaisesRegex(ValueError, "marginal"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["marginal"]["revisions"]["A"]["points"][0][
            "peak_rss_bytes"
        ] += 1
        with self.assertRaisesRegex(ValueError, "peak"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["marginal"]["formula"] = "wrong"
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["marginal"]["comparison"]["candidate_over_baseline"] *= 2
        with self.assertRaisesRegex(ValueError, "comparison"):
            abba_report.validate_report(corrupt)


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher_root = tempfile.TemporaryDirectory()
        cls.launcher = vt_run.build_launcher(
            Path(cls.launcher_root.name), {}
        )

    @classmethod
    def tearDownClass(cls):
        cls.launcher_root.cleanup()

    def test_execute_sample_records_success_and_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revisions = _fake_revisions(root)
            cfg = abba.configuration("S1", size=3, workers=2)
            ok = _write_fake_script(root / "ok", "ok")
            success = abba.execute_sample(
                self.launcher,
                ok,
                "S1",
                cfg,
                "A",
                revisions["A"],
                phase="measured",
                block=0,
                slot=0,
                sequence=0,
                timeout=30,
            )
            self.assertEqual(success["status"], "measured")
            self.assertEqual(success["exit_status"], 0)
            self.assertTrue(success["checksum_valid"])
            self.assertEqual(success["verification"]["checksum"], 6)
            self.assertGreater(success["metrics"]["peak_rss_bytes"], 0)
            self.assertEqual(success["metrics"]["elapsed_ns"], 10000)
            self.assertIsNone(success["size"])

            failure_script = _write_fake_script(root / "fail", "fail")
            failure = abba.execute_sample(
                self.launcher,
                failure_script,
                "S1",
                cfg,
                "B",
                revisions["B"],
                phase="measured",
                block=0,
                slot=1,
                sequence=1,
                timeout=30,
            )
            self.assertEqual(failure["status"], "failed")
            self.assertEqual(failure["exit_status"], 3)
            self.assertFalse(failure["checksum_valid"])
            self.assertIsNone(failure["metrics"])
            self.assertIn("exited 3", failure["reason"])
            self.assertIn("synthetic stdout", failure["stdout_tail"])
            self.assertIn("synthetic failure", failure["stderr_tail"])

            bad_script = _write_fake_script(root / "bad", "bad_checksum")
            bad = abba.execute_sample(
                self.launcher,
                bad_script,
                "S1",
                cfg,
                "A",
                revisions["A"],
                phase="measured",
                block=0,
                slot=0,
                sequence=2,
                timeout=30,
            )
            self.assertEqual(bad["status"], "failed")
            self.assertEqual(bad["exit_status"], 0)
            self.assertFalse(bad["checksum_valid"])
            self.assertIsNone(bad["verification"])
            self.assertIn("verification failed", bad["reason"])
            self.assertIn("checksum", bad["reason"])

    def test_configuration_abba_order_and_feature_gating(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revisions = _fake_revisions(root)
            scratch = root / "scratch"
            scratch.mkdir()
            s1 = abba.workload_spec(
                "S1", abba.configuration("S1", size=3, workers=2)
            )
            with mock.patch.object(
                abba,
                "compile_workload",
                side_effect=_fake_compile_factory(),
            ):
                case, failures = abba.run_configuration(
                    s1,
                    revisions,
                    scratch,
                    {},
                    self.launcher,
                    {},
                    blocks=2,
                    warmups=2,
                    bootstrap_resamples=100,
                    bootstrap_seed=7,
                    timeout=30,
                )
            self.assertEqual(failures, [])
            self.assertEqual(case["status"], "measured")
            self.assertEqual(case["revisions"]["A"]["status"], "measured")
            self.assertEqual(case["revisions"]["B"]["status"], "measured")
            self.assertTrue(all(block["complete"] for block in case["blocks"]))
            self.assertEqual(
                case["statistics"]["complete_blocks"], 2
            )
            self.assertFalse(case["statistics"]["minimum_met"])
            self.assertAlmostEqual(
                case["statistics"]["metrics"]["elapsed_ns"][
                    "median_paired_ratio"
                ],
                1.0,
            )
            warmups = [
                run for run in case["runs"] if run["phase"] == "warmup"
            ]
            self.assertEqual(
                [run["revision"] for run in warmups],
                ["A", "B", "B", "A"],
            )
            self.assertEqual(
                [run["warmup_index"] for run in warmups],
                [0, 0, 1, 1],
            )
            for block_index in range(2):
                measured = sorted(
                    (
                        run
                        for run in case["runs"]
                        if run["phase"] == "measured"
                        and run["block"] == block_index
                    ),
                    key=lambda run: run["slot"],
                )
                self.assertEqual(
                    [run["revision"] for run in measured],
                    ["A", "B", "B", "A"],
                )
                self.assertEqual(
                    [run["sequence"] for run in measured],
                    sorted(run["sequence"] for run in measured),
                )

            provider_path = (
                Path(revisions["B"]["std"]).parent
                / "runtime"
                / "native"
                / "rt_sched_tpc.c"
            )
            provider_path.write_text("", encoding="utf-8")
            t1 = abba.workload_spec(
                "T1",
                abba.configuration(
                    "T1", size=3, workers=2, shards=2, mode="tpc"
                ),
            )
            with mock.patch.object(
                abba,
                "compile_workload",
                side_effect=_fake_compile_factory(),
            ):
                feature, feature_failures = abba.run_configuration(
                    t1,
                    revisions,
                    scratch,
                    {},
                    self.launcher,
                    {},
                    blocks=2,
                    warmups=1,
                    bootstrap_resamples=100,
                    bootstrap_seed=7,
                    timeout=30,
                )
            self.assertEqual(feature_failures, [])
            self.assertEqual(feature["status"], "feature_unavailable")
            self.assertEqual(
                feature["revisions"]["A"]["status"], "feature_unavailable"
            )
            self.assertEqual(
                feature["revisions"]["B"]["status"], "measured"
            )
            self.assertIsNone(feature["statistics"])
            self.assertTrue(
                all(not block["complete"] for block in feature["blocks"])
            )
            self.assertFalse(
                any(run["revision"] == "A" for run in feature["runs"])
            )
            self.assertEqual(
                sum(
                    run["revision"] == "B" and run["phase"] == "measured"
                    for run in feature["runs"]
                ),
                4,
            )
            self.assertEqual(
                sum(
                    run["revision"] == "B" and run["phase"] == "warmup"
                    for run in feature["runs"]
                ),
                1,
            )

    def test_run_abba_end_to_end_and_main_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revisions = _fake_revisions(
                root, providers_b=("rt_sched_tpc.c",)
            )
            output_dir = root / "out"
            argv = _test_cli_args(output_dir, **{"--warmups": "1"})
            args = abba.build_parser().parse_args(argv)
            with (
                mock.patch.object(
                    abba,
                    "_manifest_revisions",
                    return_value=revisions,
                ),
                mock.patch.object(abba, "host_info", return_value=_host()),
                mock.patch.object(
                    abba,
                    "harness_info",
                    return_value={"revision": "2" * 40, "dirty": False},
                ),
                mock.patch.object(
                    abba,
                    "compile_workload",
                    side_effect=_fake_compile_factory(),
                ),
            ):
                report = abba.run_abba(args)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["failures"], [])
            self.assertEqual(
                [case["id"] for case in report["cases"]],
                [
                    "S1-512",
                    "S2-512",
                    "W1-1w",
                    "W1-2w",
                    "M1",
                    "M2",
                    "L1",
                    "T1",
                    "E1",
                    "C1",
                    "P1",
                ],
            )
            self.assertEqual(
                [case["status"] for case in report["cases"]],
                [
                    "measured",
                    "measured",
                    "measured",
                    "measured",
                    "measured",
                    "measured",
                    "measured",
                    "feature_unavailable",
                    "feature_unavailable",
                    "feature_unavailable",
                    "feature_unavailable",
                ],
            )
            t1 = next(case for case in report["cases"] if case["id"] == "T1")
            self.assertEqual(
                t1["revisions"]["A"]["status"],
                "feature_unavailable",
            )
            self.assertEqual(
                t1["revisions"]["B"]["status"], "measured"
            )
            self.assertEqual(report["marginal"]["sizes"], [10, 20])
            self.assertEqual(len(report["marginal"]["runs"]), 4)
            self.assertEqual(
                report["marginal"]["revisions"]["A"]["status"], "measured"
            )
            self.assertEqual(
                report["marginal"]["revisions"]["B"]["status"], "measured"
            )
            self.assertEqual(
                [point["size"] for point in report["marginal"]["revisions"]["A"]["points"]],
                [10, 20],
            )
            self.assertEqual(
                report["manifest"]["revisions"]["A"]["compiler_sha256_verified"],
                report["manifest"]["revisions"]["A"]["compiler_sha256"],
            )
            abba_report.validate_report(report)
            with mock.patch.object(abba, "run_abba", return_value=report):
                code = abba.main(argv)
            self.assertEqual(code, 0)
            json_path = output_dir / "abba-report.json"
            md_path = output_dir / "abba-report.md"
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            abba_report.validate_report(loaded)
            markdown = md_path.read_text(encoding="utf-8")
            self.assertIn("feature_unavailable", markdown)
            self.assertIn("B_marginal", markdown)

    def test_run_abba_fails_hard_when_both_supported_feature_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revisions = _fake_revisions(
                root,
                providers_a=("rt_sched_tpc.c",),
                providers_b=("rt_sched_tpc.c",),
            )
            output_dir = root / "failed-out"
            argv = _test_cli_args(
                output_dir,
                **{
                    "--blocks": "1",
                    "--warmups": "1",
                },
            )
            args = abba.build_parser().parse_args(argv)
            with (
                mock.patch.object(
                    abba,
                    "_manifest_revisions",
                    return_value=revisions,
                ),
                mock.patch.object(abba, "host_info", return_value=_host()),
                mock.patch.object(
                    abba,
                    "harness_info",
                    return_value={"revision": "2" * 40, "dirty": False},
                ),
                mock.patch.object(
                    abba,
                    "compile_workload",
                    side_effect=_fake_compile_factory(
                        {("B", "T1"): "fail"}
                    ),
                ),
            ):
                report = abba.run_abba(args)
            self.assertEqual(report["status"], "failed")
            self.assertTrue(report["failures"])
            case = next(
                case for case in report["cases"] if case["id"] == "T1"
            )
            self.assertEqual(case["status"], "failed")
            self.assertNotEqual(case["status"], "feature_unavailable")
            self.assertEqual(case["revisions"]["B"]["status"], "failed")
            self.assertIsNone(case["statistics"])
            failed_runs = [
                run for run in case["runs"] if run["status"] == "failed"
            ]
            self.assertEqual(len(failed_runs), 1)
            self.assertEqual(failed_runs[0]["exit_status"], 3)
            self.assertIn("synthetic failure", failed_runs[0]["stderr_tail"])
            self.assertTrue(
                all(not block["complete"] for block in case["blocks"])
            )
            abba_report.validate_report(report)
            with mock.patch.object(abba, "run_abba", return_value=report):
                code = abba.main(argv)
            self.assertEqual(code, 1)
            written = json.loads(
                (output_dir / "abba-report.json").read_text(encoding="utf-8")
            )
            abba_report.validate_report(written)

    def test_marginal_auditor_formula_and_failure_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            revisions = _fake_revisions(root)
            scratch = root / "scratch"
            scratch.mkdir()
            with mock.patch.object(
                abba,
                "compile_workload",
                side_effect=_fake_compile_factory(),
            ):
                marginal, failures = abba.run_marginal_auditor(
                    revisions,
                    scratch,
                    {},
                    self.launcher,
                    {},
                    sizes=[10, 20],
                    samples_per_size=2,
                    timeout=30,
                    workers=2,
                )
            self.assertEqual(failures, [])
            self.assertEqual(
                [run["sequence"] for run in marginal["runs"]],
                list(range(8)),
            )
            for size in (10, 20):
                runs = [
                    run for run in marginal["runs"] if run["size"] == size
                ]
                self.assertEqual(
                    [run["revision"] for run in runs],
                    ["A", "B", "B", "A"],
                )
            for side in ("A", "B"):
                revision = marginal["revisions"][side]
                self.assertEqual(revision["status"], "measured")
                self.assertEqual(
                    [point["size"] for point in revision["points"]],
                    [10, 20],
                )
                self.assertTrue(
                    all(len(point["run_indices"]) == 2 for point in revision["points"])
                )
                self.assertEqual(len(revision["marginal"]), 1)
                self.assertEqual(
                    revision["marginal"][0]["formula"],
                    abba_report.MARGINAL_FORMULA,
                )
            report = copy.deepcopy(_base_report())
            report["marginal"] = marginal
            abba_report.validate_report(report)

            failed_scratch = root / "failed-scratch"
            failed_scratch.mkdir()
            with mock.patch.object(
                abba,
                "compile_workload",
                side_effect=_fake_compile_factory(
                    {("B", "S2"): "fail"}
                ),
            ):
                failed_marginal, failed_records = (
                    abba.run_marginal_auditor(
                        revisions,
                        failed_scratch,
                        {},
                        self.launcher,
                        {},
                        sizes=[10, 20],
                        samples_per_size=1,
                        timeout=30,
                        workers=2,
                    )
                )
            self.assertEqual(len(failed_records), 1)
            self.assertEqual(failed_records[0]["source"], "marginal")
            self.assertEqual(failed_records[0]["revision"], "B")
            self.assertEqual(failed_records[0]["size"], 10)
            self.assertEqual(
                failed_marginal["revisions"]["A"]["status"], "measured"
            )
            self.assertEqual(
                failed_marginal["revisions"]["B"]["status"], "failed"
            )
            self.assertIsNone(
                failed_marginal["revisions"]["B"]["linear"]
            )
            self.assertEqual(
                failed_marginal["revisions"]["B"]["marginal"], []
            )
            self.assertIsNone(
                failed_marginal["comparison"]["candidate_over_baseline"]
            )
            report = copy.deepcopy(_base_report())
            report["marginal"] = failed_marginal
            report["failures"] = failed_records
            report["status"] = "failed"
            abba_report.validate_report(report)

    def test_cli_defaults_and_size_validation(self):
        parser = abba.build_parser()
        args = parser.parse_args(
            [
                "--baseline-compiler",
                "/tmp/a/kova",
                "--baseline-std",
                "/tmp/a/std",
                "--baseline-label",
                "0.5.1",
                "--candidate-compiler",
                "/tmp/b/kova",
                "--candidate-std",
                "/tmp/b/std",
                "--candidate-label",
                "0.5.2",
                "--output-dir",
                "/tmp/out",
            ]
        )
        self.assertEqual(args.matrix, "smoke")
        self.assertIsNone(args.blocks)
        self.assertEqual(args.warmups, 2)
        self.assertEqual(args.order, "ABBA")
        self.assertEqual(
            args.marginal_sizes, [10000, 50000, 100000]
        )
        self.assertEqual(
            abba.parse_sizes("10000,50000,100000,1000000"),
            [10000, 50000, 100000, 1000000],
        )
        for invalid in ("10,10", "0,10", "1000001", "10"):
            with self.subTest(invalid=invalid), self.assertRaises(
                Exception
            ):
                abba.parse_sizes(invalid)


if __name__ == "__main__":
    unittest.main()
