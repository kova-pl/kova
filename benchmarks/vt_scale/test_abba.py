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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
import abba
import abba_report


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


def _base_report() -> dict:
    configuration = {
        "size": 512,
        "workers": 4,
        "producers": 0,
        "shards": 0,
        "mode": "ws",
        "policy": "default",
        "requests": 1,
        "payload_bytes": 0,
        "channel_capacity": 0,
    }
    workload = {
        "id": "S1-512",
        "case": "S1",
        "configuration": copy.deepcopy(configuration),
        "provider": None,
    }
    runs = []
    blocks = []
    sequence = 0
    for block_index in range(2):
        a_elapsed = [1000 + block_index * 200, 1120 + block_index * 200]
        b_elapsed = [800 + block_index * 200, 860 + block_index * 200]
        times = [a_elapsed[0], b_elapsed[0], b_elapsed[1], a_elapsed[1]]
        rss = [200_000_000, 180_000_000, 182_000_000, 202_000_000]
        cpu = [1000, 900, 920, 1010]
        start = len(runs)
        for slot, revision in enumerate(abba_report.ABBA_ORDER):
            runs.append(
                _run(
                    sequence,
                    revision,
                    "measured",
                    size=512,
                    block=block_index,
                    slot=slot,
                    elapsed=times[slot],
                    rss=rss[slot],
                    cpu=cpu[slot],
                )
            )
            sequence += 1
        block_runs = runs[start : start + 4]
        a_runs = [block_runs[0], block_runs[3]]
        b_runs = [block_runs[1], block_runs[2]]
        metric_names = set.intersection(
            *(set(run["metrics"]) for run in block_runs)
        )
        ratios = {
            metric: abba_report.paired_block_ratio(
                [run["metrics"][metric] for run in a_runs],
                [run["metrics"][metric] for run in b_runs],
            )
            for metric in sorted(metric_names)
        }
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
    case = {
        "id": "S1-512",
        "case": "S1",
        "configuration": copy.deepcopy(configuration),
        "provider": None,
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
                "source": "workloads/spawn_join.kova",
            }
            for revision in ("A", "B")
        },
        "runs": runs,
        "blocks": blocks,
        "statistics": {
            "complete_blocks": 2,
            "expected_blocks": 2,
            "minimum_complete_blocks": 10,
            "minimum_met": False,
            "metrics": metrics,
        },
    }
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
            "matrix": "smoke",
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
            "workloads": [workload],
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
        "cases": [case],
        "marginal": _marginal(),
        "failures": [],
    }


def _feature_report() -> dict:
    report = _base_report()
    configuration = {
        "size": 512,
        "workers": 4,
        "producers": 0,
        "shards": 4,
        "mode": "tpc",
        "policy": "default",
        "requests": 1,
        "payload_bytes": 0,
        "channel_capacity": 0,
    }
    workload = {
        "id": "T1",
        "case": "T1",
        "configuration": configuration,
        "provider": "rt_sched_tpc.c",
    }
    report["manifest"]["workloads"] = [workload]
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
                    size=512,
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
    report["cases"] = [
        {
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
    ]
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
        dropped = copy.deepcopy(failed)
        dropped["failures"] = []
        dropped["status"] = "complete"
        with self.assertRaisesRegex(ValueError, "failure not preserved|preserved"):
            abba_report.validate_report(dropped)

    def test_feature_unavailable_is_distinct_from_measured(self):
        report = abba_report.validate_report(_feature_report())
        case = report["cases"][0]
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
        corrupt["cases"][0]["revisions"]["A"]["provider_present"] = True
        with self.assertRaisesRegex(ValueError, "provider"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["provider"] = None
        corrupt["manifest"]["workloads"][0]["provider"] = None
        with self.assertRaisesRegex(ValueError, "core workload"):
            abba_report.validate_report(corrupt)
        corrupt = copy.deepcopy(report)
        corrupt["cases"][0]["blocks"][0]["complete"] = True
        corrupt["cases"][0]["blocks"][0]["ratios"] = {"elapsed_ns": 1.0}
        with self.assertRaises(ValueError):
            abba_report.validate_report(corrupt)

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


if __name__ == "__main__":
    unittest.main()
