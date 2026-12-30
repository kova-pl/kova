# verify_cmd: python3 -B -m unittest benchmarks/vt_scale/test_abba.py benchmarks/vt_scale/tests/test_vt_scale.py benchmarks/vt_scale/tests/test_capacity.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
"""Paired ABBA statistics and report generation for VT-Next-4."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import statistics
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

HERE = Path(__file__).resolve().parent
ABBA_ORDER = ("A", "B", "B", "A")
SCHEMA_PATH = HERE / "abba_schema.json"
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
MARGINAL_FORMULA = "(M(N2) - M(N1)) / (N2 - N1)"
METRIC_DIRECTIONS = {
    "elapsed_ns": "lower_is_better",
    "operations_per_second": "higher_is_better",
    "peak_rss_bytes": "lower_is_better",
    "cpu_ns": "lower_is_better",
    "p50_ns": "lower_is_better",
    "p99_ns": "lower_is_better",
    "p999_ns": "lower_is_better",
    "teardown_ns": "lower_is_better",
    "recovery_ns": "lower_is_better",
    "enqueue_ns": "lower_is_better",
    "bytes_per_live_task": "lower_is_better",
    "ns_per_selection": "lower_is_better",
    "miss_ratio": "lower_is_better",
    "steals_per_second": "higher_is_better",
    "enqueues_per_second": "higher_is_better",
}
POLICY_MULTIPLIER = {"default": 0, "custom": 1, "batch": 2}
FEATURE_PROVIDERS = {
    "T1": "rt_sched_tpc.c",
    "E1": "rt_sched_policy.c",
    "C1": "rt_sched_sysmon.c",
    "P1": "rt_sched_policy.c",
}


def configuration(
    case: str,
    *,
    size: int,
    workers: int = 4,
    producers: int = 0,
    shards: int = 0,
    mode: str = "ws",
    policy: str = "default",
    requests: int = 1,
    payload_bytes: int = 0,
    channel_capacity: int = 0,
) -> dict[str, Any]:
    return {
        "size": size,
        "workers": workers,
        "producers": producers,
        "shards": shards,
        "mode": mode,
        "policy": policy,
        "requests": requests,
        "payload_bytes": payload_bytes,
        "channel_capacity": channel_capacity,
    }


def workload_id(case: str, cfg: dict[str, Any]) -> str:
    if case in ("S1", "S2"):
        return f"{case}-{cfg['size']}"
    if case == "W1":
        return f"W1-{cfg['workers']}w"
    return case


def canonical_matrix(matrix: str) -> list[dict[str, Any]]:
    if matrix == "smoke":
        rows = [
            ("S1", configuration("S1", size=512, workers=4)),
            ("S2", configuration("S2", size=512, workers=4)),
            ("W1", configuration("W1", size=512, workers=1)),
            ("W1", configuration("W1", size=512, workers=2)),
            ("M1", configuration("M1", size=512, workers=1, producers=2)),
            ("M2", configuration("M2", size=512, workers=4, producers=2)),
            (
                "L1",
                configuration(
                    "L1", size=512, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1", size=512, workers=4, shards=4, mode="tpc"
                ),
            ),
            ("E1", configuration("E1", size=64, workers=1, policy="edf")),
            ("C1", configuration("C1", size=4, workers=1)),
            ("P1", configuration("P1", size=32768, workers=4)),
        ]
    elif matrix == "medium":
        rows = [
            ("S1", configuration("S1", size=100000, workers=4)),
            ("S2", configuration("S2", size=100000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=1)),
            ("W1", configuration("W1", size=100000, workers=2)),
            ("W1", configuration("W1", size=100000, workers=4)),
            (
                "M1",
                configuration("M1", size=100000, workers=1, producers=4),
            ),
            (
                "M2",
                configuration("M2", size=100000, workers=4, producers=4),
            ),
            (
                "L1",
                configuration(
                    "L1", size=100000, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1",
                    size=100000,
                    workers=4,
                    shards=4,
                    mode="tpc",
                ),
            ),
            (
                "E1",
                configuration("E1", size=100000, workers=1, policy="edf"),
            ),
            ("C1", configuration("C1", size=100, workers=1)),
            ("P1", configuration("P1", size=100000, workers=4)),
        ]
    elif matrix == "full":
        rows = [
            ("S1", configuration("S1", size=100000, workers=4)),
            ("S1", configuration("S1", size=1000000, workers=4)),
            ("S2", configuration("S2", size=100000, workers=4)),
            ("S2", configuration("S2", size=1000000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=1)),
            ("W1", configuration("W1", size=100000, workers=2)),
            ("W1", configuration("W1", size=100000, workers=4)),
            ("W1", configuration("W1", size=100000, workers=8)),
            (
                "M1",
                configuration("M1", size=100000, workers=1, producers=4),
            ),
            (
                "M2",
                configuration("M2", size=100000, workers=4, producers=4),
            ),
            (
                "L1",
                configuration(
                    "L1", size=100000, workers=1, channel_capacity=1
                ),
            ),
            (
                "T1",
                configuration(
                    "T1",
                    size=100000,
                    workers=4,
                    shards=4,
                    mode="tpc",
                ),
            ),
            (
                "E1",
                configuration("E1", size=100000, workers=1, policy="edf"),
            ),
            ("C1", configuration("C1", size=100, workers=1)),
            ("P1", configuration("P1", size=100000, workers=4)),
        ]
    else:
        raise ValueError(f"unknown matrix: {matrix}")
    return [
        {
            "id": workload_id(case, cfg),
            "case": case,
            "configuration": cfg,
            "provider": FEATURE_PROVIDERS.get(case),
        }
        for case, cfg in rows
    ]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _finite_number(value: Any, path: str) -> float:
    _require(
        type(value) in (int, float) and math.isfinite(value),
        f"{path}: expected finite number",
    )
    return float(value)


def _log_values(values: Sequence[float], label: str) -> list[float]:
    items = list(values)
    _require(items, f"{label}: expected at least one sample")
    result = []
    for index, value in enumerate(items):
        number = _finite_number(value, f"{label}[{index}]")
        _require(number > 0, f"{label}[{index}]: expected positive value")
        result.append(math.log(number))
    return result


def block_order(order: str = "ABBA") -> tuple[str, str, str, str]:
    if order != "ABBA":
        raise ValueError("only the strict ABBA execution order is supported")
    return ABBA_ORDER


def balanced_schedule(count_per_revision: int) -> list[str]:
    if count_per_revision < 1:
        return []
    schedule: list[str] = []
    remaining = {"A": count_per_revision, "B": count_per_revision}
    while remaining["A"] or remaining["B"]:
        for revision in ABBA_ORDER:
            if remaining[revision] > 0:
                schedule.append(revision)
                remaining[revision] -= 1
    return schedule


def paired_block_ratio(
    baseline: Sequence[float],
    candidate: Sequence[float],
) -> float:
    a_values = _log_values(baseline, "baseline")
    b_values = _log_values(candidate, "candidate")
    return math.exp(statistics.fmean(b_values) - statistics.fmean(a_values))


def median_paired_ratio(ratios: Sequence[float]) -> float:
    values = [_finite_number(value, "ratio") for value in ratios]
    _require(values, "ratios: expected at least one block")
    _require(all(value > 0 for value in values), "ratios: expected positive values")
    return float(statistics.median(values))


def _quantile(ordered: Sequence[float], probability: float) -> float:
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(ordered[lower])
    fraction = position - lower
    return float(ordered[lower] * (1 - fraction) + ordered[upper] * fraction)


def bootstrap_ci(
    ratios: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = 5000,
    seed: int = 0,
) -> dict[str, Any]:
    values = [_finite_number(value, "ratio") for value in ratios]
    _require(values, "ratios: expected at least one block")
    _require(all(value > 0 for value in values), "ratios: expected positive values")
    _require(0 < confidence < 1, "confidence must be between 0 and 1")
    _require(resamples > 0, "resamples must be positive")
    rng = random.Random(seed)
    medians = []
    size = len(values)
    for _ in range(resamples):
        sample = [values[rng.randrange(size)] for _ in range(size)]
        medians.append(statistics.median(sample))
    medians.sort()
    alpha = (1 - confidence) / 2
    return {
        "low": _quantile(medians, alpha),
        "high": _quantile(medians, 1 - alpha),
        "confidence": confidence,
        "resamples": resamples,
        "seed": seed,
        "method": "percentile_bootstrap",
    }


def marginal_pair(
    n1: int,
    m1: float,
    n2: int,
    m2: float,
) -> dict[str, Any]:
    _require(type(n1) is int and type(n2) is int, "marginal sizes must be integers")
    _require(n1 > 0 and n2 > n1, "marginal sizes must be positive and increasing")
    first = _finite_number(m1, "m1")
    second = _finite_number(m2, "m2")
    _require(first >= 0 and second >= 0, "peak RSS values must be non-negative")
    delta_tasks = n2 - n1
    delta_bytes = second - first
    marginal = delta_bytes / delta_tasks
    return {
        "from_size": n1,
        "to_size": n2,
        "delta_tasks": delta_tasks,
        "m1_bytes": first,
        "m2_bytes": second,
        "delta_bytes": delta_bytes,
        "b_marginal_bytes_per_task": marginal,
        "formula": MARGINAL_FORMULA,
    }


def summarize_marginal(
    sizes: Sequence[int],
    peak_rss_bytes: Sequence[float],
) -> dict[str, Any]:
    size_list = list(sizes)
    rss_list = [_finite_number(value, "peak_rss_bytes") for value in peak_rss_bytes]
    _require(len(size_list) >= 2, "at least two population sizes are required")
    _require(len(size_list) == len(rss_list), "sizes and RSS counts must match")
    _require(
        all(type(size) is int and size > 0 for size in size_list),
        "sizes must be positive integers",
    )
    _require(
        all(left < right for left, right in zip(size_list, size_list[1:])),
        "sizes must be strictly increasing",
    )
    _require(all(value >= 0 for value in rss_list), "RSS must be non-negative")
    pairs = [
        marginal_pair(n1, m1, n2, m2)
        for n1, m1, n2, m2 in zip(
            size_list, rss_list, size_list[1:], rss_list[1:]
        )
    ]
    mean_x = statistics.fmean(size_list)
    mean_y = statistics.fmean(rss_list)
    sxx = sum((size - mean_x) ** 2 for size in size_list)
    _require(sxx > 0, "sizes must contain variance")
    sxy = sum(
        (size - mean_x) * (value - mean_y)
        for size, value in zip(size_list, rss_list)
    )
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    ss_total = sum((value - mean_y) ** 2 for value in rss_list)
    ss_residual = sum(
        (value - (intercept + slope * size)) ** 2
        for size, value in zip(size_list, rss_list)
    )
    r_squared = 1.0 if ss_total == 0 else 1.0 - ss_residual / ss_total
    return {
        "pairs": pairs,
        "slope_bytes_per_task": slope,
        "b_marginal_bytes_per_task": slope,
        "fixed_bytes_intercept": intercept,
        "r_squared": r_squared,
    }


def expected_checksum(case: str, submitted: int) -> int:
    return _expected_checksum(case, submitted)


@lru_cache(None)
def _expected_checksum(case: str, submitted: int) -> int:
    if case != "W1":
        return submitted * (submitted + 1) // 2
    coefficient, offset = 1, 0
    for _ in range(512):
        coefficient = 17 * coefficient % 1000003
        offset = (17 * offset + 3) % 1000003
    return sum(
        (coefficient * index + offset) % 1000003
        for index in range(1, submitted + 1)
    )


def _resolve_ref(spec: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in spec:
        name = spec["$ref"].split("/")[-1]
        spec = root["$defs"][name]
    return spec


def _shape(value: Any, spec: dict[str, Any], path: str = "$") -> None:
    spec = _resolve_ref(spec, SCHEMA)
    if "anyOf" in spec:
        failures = []
        for option in spec["anyOf"]:
            try:
                _shape(value, option, path)
                return
            except ValueError as exc:
                failures.append(str(exc))
        raise ValueError(f"{path}: no anyOf branch matched: {failures}")
    if "const" in spec:
        expected = spec["const"]
        _require(
            type(value) is type(expected) and value == expected,
            f"{path}: expected {expected!r}",
        )
    if "enum" in spec:
        _require(
            any(type(value) is type(item) and value == item for item in spec["enum"]),
            f"{path}: value {value!r} is not allowed",
        )
    if "type" not in spec:
        return
    allowed = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
    kind = {
        int: "integer",
        str: "string",
        list: "array",
        dict: "object",
        float: "number",
        bool: "boolean",
        type(None): "null",
    }.get(type(value))
    _require(
        kind in allowed or (kind == "integer" and "number" in allowed),
        f"{path}: expected type {allowed}, got {type(value).__name__}",
    )
    if kind == "object":
        properties = spec.get("properties", {})
        required = spec.get("required", [])
        _require(
            len(value) >= spec.get("minProperties", 0),
            f"{path}: too few properties",
        )
        for key in required:
            _require(key in value, f"{path}: missing {key}")
        additional = spec.get("additionalProperties", True)
        for key, item in value.items():
            if key in properties:
                _shape(item, properties[key], f"{path}.{key}")
            elif additional is False:
                raise ValueError(f"{path}: unexpected property {key}")
            elif isinstance(additional, dict):
                _shape(item, additional, f"{path}.{key}")
    elif kind == "array":
        _require(
            spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", math.inf),
            f"{path}: wrong item count",
        )
        if spec.get("uniqueItems"):
            _require(len(set(value)) == len(value), f"{path}: duplicate items")
        for index, item in enumerate(value):
            _shape(item, spec.get("items", {}), f"{path}[{index}]")
    elif kind == "string":
        _require(len(value) >= spec.get("minLength", 0), f"{path}: too short")
        if "maxLength" in spec:
            _require(len(value) <= spec["maxLength"], f"{path}: too long")
        if "pattern" in spec:
            _require(
                re.fullmatch(spec["pattern"], value) is not None,
                f"{path}: pattern mismatch",
            )
    elif kind in ("integer", "number"):
        _require(math.isfinite(value), f"{path}: non-finite number")
        _require(
            value >= spec.get("minimum", -math.inf),
            f"{path}: below minimum",
        )
        if "exclusiveMinimum" in spec:
            _require(
                value > spec["exclusiveMinimum"],
                f"{path}: must exceed exclusive minimum",
            )
        if "maximum" in spec:
            _require(value <= spec["maximum"], f"{path}: above maximum")


def _close(left: float, right: float, label: str) -> None:
    tolerance = 1e-9 * max(1.0, abs(left), abs(right))
    _require(abs(left - right) <= tolerance, f"{label}: value mismatch")


def _check_verification(
    verification: dict[str, Any] | None,
    *,
    case_name: str,
    expected_size: int,
    path: str,
) -> None:
    if verification is None:
        return
    _require(verification["valid"] is True, f"{path}: invalid verification")
    _require(verification["failures"] == 0, f"{path}: verification failures")
    _require(
        verification["completed"] == verification["submitted"],
        f"{path}: incomplete count",
    )
    expected_digest = hashlib.sha256(
        f"{verification['completed']} {verification['checksum']}\n".encode()
    ).hexdigest()
    _require(
        verification["sha256"] == expected_digest,
        f"{path}: verification digest mismatch",
    )
    submitted = verification["submitted"]
    _require(submitted == expected_size, f"{path}: submitted size mismatch")
    _require(
        verification["checksum"] == expected_checksum(case_name, submitted),
        f"{path}: checksum mismatch",
    )


def _check_run(run: dict[str, Any], path: str, *, marginal: bool = False) -> None:
    if marginal:
        _require(run["phase"] == "measured", f"{path}: marginal phase")
        _require(
            run["block"] is None
            and run["slot"] is None
            and run["warmup_index"] is None,
            f"{path}: marginal block/slot",
        )
        _require(run.get("size") is not None, f"{path}: marginal size")
    elif run["phase"] == "warmup":
        _require(run["block"] is None and run["slot"] is None, f"{path}: block/slot")
        _require(run["warmup_index"] is not None, f"{path}: warmup index")
    else:
        _require(
            run["block"] is not None and run["slot"] is not None,
            f"{path}: measured block/slot",
        )
        _require(run["warmup_index"] is None, f"{path}: warmup index on measured")
        _require(
            run["revision"] == ABBA_ORDER[run["slot"]],
            f"{path}: ABBA slot mismatch",
        )
    if run["status"] == "measured":
        _require(run["exit_status"] == 0, f"{path}: measured exit status")
        _require(run["checksum_valid"] is True, f"{path}: checksum flag")
        _require(run["metrics"] is not None, f"{path}: missing metrics")
        _require(run["verification"] is not None, f"{path}: missing verification")
        _require(
            run["verification"]["valid"] is True,
            f"{path}: verification valid flag",
        )
    else:
        _require(bool(run.get("reason")), f"{path}: failed run needs reason")


def _check_case(
    case: dict[str, Any],
    manifest: dict[str, Any],
    failures: list[dict[str, Any]],
) -> None:
    case_id = case["id"]
    expected_blocks = manifest["execution"]["blocks"]
    warmups = manifest["execution"]["warmup_per_revision"]
    runs = case["runs"]
    _require(
        [run["sequence"] for run in runs] == list(range(len(runs))),
        f"{case_id}: run sequence is not contiguous",
    )
    unavailable = {
        name
        for name in ("A", "B")
        if case["revisions"][name]["status"] == "feature_unavailable"
    }
    expected_schedule = [
        (block, slot, revision)
        for block in range(expected_blocks)
        for slot, revision in enumerate(ABBA_ORDER)
        if revision not in unavailable
    ]
    measured_runs = [
        run for run in runs if run["phase"] == "measured"
    ]
    observed_schedule = [
        (run["block"], run["slot"], run["revision"]) for run in measured_runs
    ]
    if case["status"] == "failed" or any(
        run["status"] == "failed" for run in measured_runs
    ):
        _require(
            observed_schedule == expected_schedule[: len(observed_schedule)],
            f"{case_id}: measured runs are not in chronological ABBA order",
        )
    else:
        _require(
            observed_schedule == expected_schedule,
            f"{case_id}: measured runs are not in chronological ABBA order",
        )
    measured_indices: set[int] = set()
    for revision_name, revision in case["revisions"].items():
        build = revision["build"]
        revision_runs = [
            run for run in runs if run["revision"] == revision_name
        ]
        if revision["status"] == "feature_unavailable":
            _require(
                revision["provider_present"] is False,
                f"{case_id}.{revision_name}: provider should be absent",
            )
            _require(
                bool(revision.get("reason")),
                f"{case_id}.{revision_name}: missing unavailable reason",
            )
            _require(
                build["status"] == "not_run",
                f"{case_id}.{revision_name}: unavailable build status",
            )
            _require(
                not revision_runs,
                f"{case_id}.{revision_name}: unavailable revision has runs",
            )
        elif revision["status"] == "measured":
            _require(
                build["status"] == "ok",
                f"{case_id}.{revision_name}: measured build status",
            )
            _require(
                "binary_sha256" in revision,
                f"{case_id}.{revision_name}: missing binary hash",
            )
            _require(
                any(run["status"] == "measured" for run in revision_runs),
                f"{case_id}.{revision_name}: measured revision has no samples",
            )
        else:
            _require(
                bool(revision.get("reason")) or build["status"] == "failed",
                f"{case_id}.{revision_name}: missing failure reason",
            )
        if build["status"] == "failed":
            _require(
                bool(build.get("reason")),
                f"{case_id}.{revision_name}: build reason",
            )
            _require(
                any(
                    item["source"] == "matrix"
                    and item["case"] == case_id
                    and item["revision"] == revision_name
                    and item["phase"] == "build"
                    for item in failures
                ),
                f"{case_id}.{revision_name}: build failure not preserved",
            )
    for index, run in enumerate(runs):
        path = f"{case_id}.runs[{index}]"
        _check_run(run, path)
        revision = case["revisions"][run["revision"]]
        if run["status"] == "failed":
            _require(
                revision["status"] != "feature_unavailable",
                f"{path}: unavailable revision executed",
            )
            _require(
                any(
                    item["source"] == "matrix"
                    and item["case"] == case_id
                    and item["revision"] == run["revision"]
                    and item["sequence"] == run["sequence"]
                    for item in failures
                ),
                f"{path}: failure not preserved",
            )
        if run["phase"] == "measured":
            measured_indices.add(index)
            _require(
                run["block"] < expected_blocks,
                f"{path}: block out of range",
            )
        else:
            _require(
                run["warmup_index"] is not None
                and run["warmup_index"] < warmups,
                f"{path}: warmup index out of range",
            )
        if run["status"] == "measured":
            _check_verification(
                run["verification"],
                case_name=case["case"],
                expected_size=case["configuration"]["size"]
                * case["configuration"]["requests"],
                path=path,
            )
            if case["case"] == "P1":
                calls = run["metrics"].get("policy_calls")
                multiplier = POLICY_MULTIPLIER[case["configuration"]["policy"]]
                _require(
                    calls
                    == case["configuration"]["size"]
                    * case["configuration"]["requests"]
                    * multiplier,
                    f"{path}: policy callback count",
                )
    blocks = case["blocks"]
    _require(len(blocks) == expected_blocks, f"{case_id}: block count mismatch")
    seen_indices: set[int] = set()
    for index, block in enumerate(blocks):
        _require(
            block["block"] == index,
            f"{case_id}.blocks[{index}]: index mismatch",
        )
        a_indices = block["a_run_indices"]
        b_indices = block["b_run_indices"]
        indices = a_indices + b_indices
        _require(
            len(indices) == len(set(indices)),
            f"{case_id}.blocks[{index}]: duplicate run",
        )
        _require(
            not (set(indices) & seen_indices),
            f"{case_id}.blocks[{index}]: reused run",
        )
        seen_indices.update(indices)
        for run_index in indices:
            _require(
                0 <= run_index < len(runs),
                f"{case_id}.blocks[{index}]: bad run index",
            )
            run = runs[run_index]
            _require(
                run["phase"] == "measured" and run["block"] == index,
                f"{case_id}.blocks[{index}]: run outside block",
            )
        for run_index in a_indices:
            _require(
                runs[run_index]["revision"] == "A",
                f"{case_id}.blocks[{index}]: A index mismatch",
            )
        for run_index in b_indices:
            _require(
                runs[run_index]["revision"] == "B",
                f"{case_id}.blocks[{index}]: B index mismatch",
            )
        if block["complete"]:
            _require(
                len(a_indices) == 2 and len(b_indices) == 2,
                f"{case_id}.blocks[{index}]: incomplete sample count",
            )
            block_runs = sorted(
                (runs[run_index] for run_index in indices),
                key=lambda item: item["slot"],
            )
            _require(
                [item["slot"] for item in block_runs] == [0, 1, 2, 3],
                f"{case_id}.blocks[{index}]: missing ABBA slots",
            )
            _require(
                [item["revision"] for item in block_runs] == list(ABBA_ORDER),
                f"{case_id}.blocks[{index}]: non-ABBA order",
            )
            _require(
                all(
                    item["status"] == "measured"
                    and item["exit_status"] == 0
                    and item["checksum_valid"]
                    for item in block_runs
                ),
                f"{case_id}.blocks[{index}]: complete block with failed run",
            )
            ratios = block["ratios"]
            _require(
                ratios is not None,
                f"{case_id}.blocks[{index}]: missing ratios",
            )
            for required_metric in (
                "elapsed_ns",
                "operations_per_second",
                "peak_rss_bytes",
            ):
                _require(
                    required_metric in ratios,
                    f"{case_id}.blocks[{index}]: missing {required_metric} ratio",
                )
            a_runs = [item for item in block_runs if item["revision"] == "A"]
            b_runs = [item for item in block_runs if item["revision"] == "B"]
            for metric, value in ratios.items():
                a_values = [run["metrics"].get(metric) for run in a_runs]
                b_values = [run["metrics"].get(metric) for run in b_runs]
                _require(
                    all(
                        type(item) in (int, float) and item > 0
                        for item in a_values + b_values
                    ),
                    f"{case_id}.blocks[{index}].{metric}: non-positive metric",
                )
                _close(
                    value,
                    paired_block_ratio(a_values, b_values),
                    f"{case_id}.blocks[{index}].{metric}",
                )
        else:
            _require(
                block["ratios"] is None,
                f"{case_id}.blocks[{index}]: incomplete block has ratios",
            )
            _require(
                bool(block.get("reason")),
                f"{case_id}.blocks[{index}]: incomplete block needs reason",
            )
            _require(
                not (
                    len(a_indices) == 2
                    and len(b_indices) == 2
                    and all(runs[i]["status"] == "measured" for i in indices)
                ),
                f"{case_id}.blocks[{index}]: complete runs marked incomplete",
            )
    _require(
        seen_indices == measured_indices,
        f"{case_id}: measured runs not all accounted for in blocks",
    )
    status = case["status"]
    if status == "measured":
        _require(
            case["revisions"]["A"]["status"] == "measured"
            and case["revisions"]["B"]["status"] == "measured",
            f"{case_id}: measured case requires both revisions",
        )
        _require(
            all(block["complete"] for block in blocks),
            f"{case_id}: measured case has incomplete block",
        )
        stats = case["statistics"]
        _require(stats is not None, f"{case_id}: missing statistics")
        for revision_name in ("A", "B"):
            top_count = sum(
                1
                for run in runs
                if run["revision"] == revision_name and run["phase"] == "warmup"
            )
            measured_count = sum(
                1
                for run in runs
                if run["revision"] == revision_name and run["phase"] == "measured"
            )
            _require(
                top_count == warmups,
                f"{case_id}.{revision_name}: warmup count mismatch",
            )
            _require(
                measured_count == 2 * expected_blocks,
                f"{case_id}.{revision_name}: measured count mismatch",
            )
        _require(
            stats["expected_blocks"] == expected_blocks,
            f"{case_id}: statistics expected block mismatch",
        )
        _require(
            stats["minimum_complete_blocks"]
            == manifest["statistics"]["minimum_complete_blocks"],
            f"{case_id}: minimum block mismatch",
        )
        _require(
            stats["complete_blocks"] == expected_blocks,
            f"{case_id}: complete block count mismatch",
        )
        _require(
            stats["minimum_met"]
            == (stats["complete_blocks"] >= stats["minimum_complete_blocks"]),
            f"{case_id}: minimum_met mismatch",
        )
        common_metrics = set.intersection(
            *(set(block["ratios"]) for block in blocks)
        )
        _require(
            set(stats["metrics"]) == common_metrics,
            f"{case_id}: statistics metric set mismatch",
        )
        for metric, metric_stat in stats["metrics"].items():
            ratios = [block["ratios"][metric] for block in blocks]
            _require(
                len(metric_stat["ratios"]) == len(ratios),
                f"{case_id}.{metric}: ratio count mismatch",
            )
            for actual, expected in zip(
                metric_stat["ratios"], ratios, strict=True
            ):
                _close(actual, expected, f"{case_id}.{metric}.ratios")
            _close(
                metric_stat["median_paired_ratio"],
                median_paired_ratio(ratios),
                f"{case_id}.{metric}.median",
            )
            expected_ci = bootstrap_ci(
                ratios,
                confidence=0.95,
                resamples=manifest["statistics"]["bootstrap_resamples"],
                seed=manifest["statistics"]["bootstrap_seed"],
            )
            for key in ("low", "high"):
                _close(
                    metric_stat["ci95"][key],
                    expected_ci[key],
                    f"{case_id}.{metric}.ci95.{key}",
                )
            _require(
                metric_stat["ci95"]["resamples"]
                == manifest["statistics"]["bootstrap_resamples"]
                and metric_stat["ci95"]["seed"]
                == manifest["statistics"]["bootstrap_seed"],
                f"{case_id}.{metric}: bootstrap provenance mismatch",
            )
            _require(
                metric_stat["direction"]
                == METRIC_DIRECTIONS.get(metric, "neutral"),
                f"{case_id}.{metric}: direction mismatch",
            )
    else:
        _require(
            case["statistics"] is None,
            f"{case_id}: non-measured case has statistics",
        )
        if status == "feature_unavailable":
            _require(
                case["provider"] is not None,
                f"{case_id}: core workload unavailable",
            )
            _require(bool(case.get("reason")), f"{case_id}: missing reason")
            revision_statuses = [
                case["revisions"][name]["status"] for name in ("A", "B")
            ]
            _require(
                "feature_unavailable" in revision_statuses,
                f"{case_id}: feature_unavailable without unavailable revision",
            )
            a_status = case["revisions"]["A"]["status"]
            b_status = case["revisions"]["B"]["status"]
            _require(
                not (
                    b_status == "feature_unavailable"
                    and a_status != "feature_unavailable"
                ),
                f"{case_id}: candidate feature_unavailable requires hard failure",
            )
            if a_status == "feature_unavailable" and b_status == "feature_unavailable":
                _require(not runs, f"{case_id}: feature_unavailable case has runs")
            else:
                _require(
                    b_status == "measured",
                    f"{case_id}: baseline unavailable requires measured candidate",
                )
                _require(
                    not any(
                        item["source"] == "matrix" and item["case"] == case_id
                        for item in failures
                    ),
                    f"{case_id}: feature_unavailable case has failures",
                )
            _require(
                not any(block["complete"] for block in blocks),
                f"{case_id}: feature_unavailable case has complete block",
            )
            for revision_name in ("A", "B"):
                revision = case["revisions"][revision_name]
                revision_runs = [
                    run for run in runs if run["revision"] == revision_name
                ]
                if revision["status"] == "measured":
                    _require(
                        all(
                            run["status"] == "measured" for run in revision_runs
                        ),
                        f"{case_id}.{revision_name}: failed run in measured revision",
                    )
                    _require(
                        sum(
                            run["phase"] == "warmup" for run in revision_runs
                        )
                        == warmups,
                        f"{case_id}.{revision_name}: warmup count mismatch",
                    )
                    _require(
                        sum(
                            run["phase"] == "measured" for run in revision_runs
                        )
                        == 2 * expected_blocks,
                        f"{case_id}.{revision_name}: measured count mismatch",
                    )
                elif revision["status"] != "feature_unavailable":
                    raise ValueError(
                        f"{case_id}.{revision_name}: unexpected failed revision"
                    )
        else:
            _require(bool(case.get("reason")), f"{case_id}: missing failure reason")
            a_status = case["revisions"]["A"]["status"]
            b_status = case["revisions"]["B"]["status"]
            _require(
                not (a_status == "feature_unavailable" and b_status == "measured"),
                f"{case_id}: measured candidate with unavailable baseline "
                "must be feature_unavailable",
            )
            _require(
                not (
                    a_status == "feature_unavailable"
                    and b_status == "feature_unavailable"
                ),
                f"{case_id}: both revisions unavailable cannot be failed",
            )
            if b_status == "feature_unavailable":
                _require(
                    a_status == "failed",
                    f"{case_id}: baseline measured with candidate "
                    "feature_unavailable",
                )
                _require(
                    not runs,
                    f"{case_id}: runs recorded with candidate feature_unavailable",
                )
                if case["revisions"]["A"]["build"]["status"] != "failed":
                    _require(
                        any(
                            item["source"] == "matrix"
                            and item["case"] == case_id
                            and item["revision"] == "B"
                            and item["phase"] == "preflight"
                            for item in failures
                        ),
                        f"{case_id}: candidate feature_unavailable needs "
                        "preserved preflight failure",
                    )
            case_failures = [
                item
                for item in failures
                if item["source"] == "matrix" and item["case"] == case_id
            ]
            _require(case_failures, f"{case_id}: failed case not preserved")
            has_run_or_build_failure = any(
                run["status"] == "failed" for run in runs
            ) or any(
                revision["build"]["status"] == "failed"
                for revision in case["revisions"].values()
            )
            if not has_run_or_build_failure:
                _require(
                    any(item["phase"] == "preflight" for item in case_failures),
                    f"{case_id}: failed case needs preserved failure",
                )


def _check_marginal(
    marginal: dict[str, Any],
    failures: list[dict[str, Any]],
) -> None:
    sizes = marginal["sizes"]
    _require(
        all(left < right for left, right in zip(sizes, sizes[1:])),
        "marginal sizes must be strictly increasing",
    )
    runs = marginal["runs"]
    _require(
        [run["sequence"] for run in runs] == list(range(len(runs))),
        "marginal run sequence is not contiguous",
    )
    for index, run in enumerate(runs):
        path = f"marginal.runs[{index}]"
        _check_run(run, path, marginal=True)
        _require(run["size"] in sizes, f"{path}: invalid size")
        if run["status"] == "measured":
            _check_verification(
                run["verification"],
                case_name="S2",
                expected_size=run["size"],
                path=path,
            )
        else:
            _require(
                any(
                    item["source"] == "marginal"
                    and item["revision"] == run["revision"]
                    and item["sequence"] == run["sequence"]
                    and item["size"] == run["size"]
                    for item in failures
                ),
                f"{path}: marginal failure not preserved",
            )
    expected_per_size = marginal["samples_per_size"]
    for revision_name in ("A", "B"):
        revision = marginal["revisions"][revision_name]
        revision_indices = [
            index
            for index, run in enumerate(runs)
            if run["revision"] == revision_name
        ]
        revision_runs = [runs[index] for index in revision_indices]
        if revision["status"] == "measured":
            _require(
                len(revision_runs) == len(sizes) * expected_per_size,
                f"marginal.{revision_name}: run count mismatch",
            )
            _require(
                all(run["status"] == "measured" for run in revision_runs),
                f"marginal.{revision_name}: failed run in measured revision",
            )
            points = revision["points"]
            _require(
                [point["size"] for point in points] == sizes,
                f"marginal.{revision_name}: point sizes mismatch",
            )
            seen_indices: set[int] = set()
            for point in points:
                _require(
                    len(point["run_indices"]) == expected_per_size,
                    f"marginal.{revision_name}: point sample count",
                )
                for run_index in point["run_indices"]:
                    _require(
                        0 <= run_index < len(runs),
                        f"marginal.{revision_name}: bad run index",
                    )
                    _require(
                        run_index in revision_indices
                        and runs[run_index]["size"] == point["size"],
                        f"marginal.{revision_name}: point run mismatch",
                    )
                    seen_indices.add(run_index)
                expected_peak = statistics.median(
                    runs[run_index]["metrics"]["peak_rss_bytes"]
                    for run_index in point["run_indices"]
                )
                _close(
                    point["peak_rss_bytes"],
                    expected_peak,
                    f"marginal.{revision_name}.{point['size']}.peak",
                )
            _require(
                seen_indices == set(revision_indices),
                f"marginal.{revision_name}: unused runs",
            )
            summary = summarize_marginal(
                sizes, [point["peak_rss_bytes"] for point in points]
            )
            _require(
                len(revision["marginal"]) == len(summary["pairs"]),
                f"marginal.{revision_name}: pair count mismatch",
            )
            for actual, expected in zip(
                revision["marginal"], summary["pairs"], strict=True
            ):
                for key in (
                    "from_size",
                    "to_size",
                    "delta_tasks",
                    "m1_bytes",
                    "m2_bytes",
                    "delta_bytes",
                    "b_marginal_bytes_per_task",
                ):
                    if type(expected[key]) is int:
                        _require(
                            actual[key] == expected[key],
                            f"marginal.{revision_name}.{key} mismatch",
                        )
                    else:
                        _close(
                            actual[key],
                            expected[key],
                            f"marginal.{revision_name}.{key}",
                        )
                _require(
                    actual["formula"] == MARGINAL_FORMULA,
                    f"marginal.{revision_name}: formula mismatch",
                )
            linear = revision["linear"]
            _require(
                linear is not None,
                f"marginal.{revision_name}: missing linear fit",
            )
            for key in (
                "slope_bytes_per_task",
                "b_marginal_bytes_per_task",
                "fixed_bytes_intercept",
                "r_squared",
            ):
                _close(
                    linear[key],
                    summary[key],
                    f"marginal.{revision_name}.linear.{key}",
                )
        else:
            _require(
                bool(revision.get("reason")),
                f"marginal.{revision_name}: missing failure reason",
            )
            has_failed_run = any(
                run["status"] == "failed" for run in revision_runs
            )
            has_build_failure = any(
                item["source"] == "marginal"
                and item["revision"] == revision_name
                and item["phase"] == "build"
                for item in failures
            )
            _require(
                has_failed_run or has_build_failure,
                f"marginal.{revision_name}: failed status without failure",
            )
            _require(
                revision["linear"] is None,
                f"marginal.{revision_name}: failed revision has linear fit",
            )
            _require(
                revision["marginal"] == [],
                f"marginal.{revision_name}: failed revision has marginal pairs",
            )
    comparison = marginal["comparison"]
    for revision_name in ("A", "B"):
        revision = marginal["revisions"][revision_name]
        expected = (
            revision["linear"]["b_marginal_bytes_per_task"]
            if revision["status"] == "measured"
            else None
        )
        actual = comparison[f"{revision_name}_bytes_per_task"]
        if expected is None:
            _require(
                actual is None,
                f"marginal comparison {revision_name} mismatch",
            )
        else:
            _require(
                actual is not None,
                f"marginal comparison {revision_name} missing",
            )
            _close(actual, expected, f"marginal comparison {revision_name}")
    if (
        marginal["revisions"]["A"]["status"] == "measured"
        and marginal["revisions"]["B"]["status"] == "measured"
        and marginal["revisions"]["A"]["linear"]["b_marginal_bytes_per_task"] > 0
    ):
        expected_ratio = (
            marginal["revisions"]["B"]["linear"]["b_marginal_bytes_per_task"]
            / marginal["revisions"]["A"]["linear"]["b_marginal_bytes_per_task"]
        )
        _require(
            comparison["candidate_over_baseline"] is not None,
            "marginal comparison ratio missing",
        )
        _close(
            comparison["candidate_over_baseline"],
            expected_ratio,
            "marginal comparison ratio",
        )
    else:
        _require(
            comparison["candidate_over_baseline"] is None,
            "marginal comparison ratio should be null",
        )


def validate_report(report: dict[str, Any]) -> dict[str, Any]:
    _shape(report, SCHEMA)
    manifest = report["manifest"]
    failures = report["failures"]
    _require(manifest["schema"] == report["schema"], "manifest schema mismatch")
    _require(
        manifest["execution"]["order"] == list(ABBA_ORDER),
        "manifest ABBA order mismatch",
    )
    workloads = manifest["workloads"]
    workload_ids = [item["id"] for item in workloads]
    _require(len(workload_ids) == len(set(workload_ids)), "duplicate workload id")
    _require(
        workloads == canonical_matrix(manifest["matrix"]),
        f"manifest workloads do not match {manifest['matrix']} matrix",
    )
    case_ids = [case["id"] for case in report["cases"]]
    _require(case_ids == workload_ids, "cases do not match manifest workloads")
    for case, workload in zip(report["cases"], workloads, strict=True):
        _require(case["case"] == workload["case"], f"{case['id']}: case mismatch")
        _require(
            case["configuration"] == workload["configuration"],
            f"{case['id']}: configuration mismatch",
        )
        _require(
            case["provider"] == workload["provider"],
            f"{case['id']}: provider mismatch",
        )
    for case in report["cases"]:
        _check_case(case, manifest, failures)
    _check_marginal(report["marginal"], failures)
    for index, failure in enumerate(failures):
        if failure["source"] == "matrix" and failure["sequence"] is not None:
            matches = [
                run
                for case in report["cases"]
                if case["id"] == failure["case"]
                for run in case["runs"]
                if run["sequence"] == failure["sequence"]
                and run["revision"] == failure["revision"]
                and run["status"] == "failed"
            ]
            _require(
                matches,
                f"failures[{index}]: no matching failed matrix run",
            )
        elif failure["source"] == "marginal" and failure["sequence"] is not None:
            matches = [
                run
                for run in report["marginal"]["runs"]
                if run["sequence"] == failure["sequence"]
                and run["revision"] == failure["revision"]
                and run["status"] == "failed"
            ]
            _require(
                matches,
                f"failures[{index}]: no matching marginal run",
            )
    for revision_name in ("A", "B"):
        revision = manifest["revisions"][revision_name]
        changed = (
            revision["compiler_sha256"] != revision["compiler_sha256_verified"]
        )
        if changed:
            _require(
                any(item["source"] == "provenance" for item in failures),
                f"compiler {revision_name} changed without provenance failure",
            )
        else:
            _require(
                not any(
                    item["source"] == "provenance"
                    and item["revision"] == revision_name
                    for item in failures
                ),
                f"unexpected provenance failure for {revision_name}",
            )
    expected_status = "failed" if failures else "complete"
    _require(
        report["status"] == expected_status,
        f"overall status should be {expected_status}",
    )
    return report


def _md_cell(value: Any) -> str:
    return str("—" if value is None else value).replace("|", "\\|").replace(
        "\n", " "
    )


def _fmt_ratio(metric_stat: dict[str, Any] | None) -> str:
    if not metric_stat:
        return "—"
    interval = metric_stat["ci95"]
    return (
        f"{metric_stat['median_paired_ratio']:.4f} "
        f"[{interval['low']:.4f}, {interval['high']:.4f}]"
    )


def _fmt_number(value: float | None, decimals: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value:.{decimals}f}"


def _fmt_bytes(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f}"


def _config_label(configuration: dict[str, Any]) -> str:
    parts = [
        f"size={configuration['size']}",
        f"workers={configuration['workers']}",
    ]
    if configuration["producers"]:
        parts.append(f"producers={configuration['producers']}")
    if configuration["shards"]:
        parts.append(f"shards={configuration['shards']}")
    if configuration["mode"] != "ws":
        parts.append(f"mode={configuration['mode']}")
    if configuration["policy"] != "default":
        parts.append(f"policy={configuration['policy']}")
    return ", ".join(parts)


def render_markdown(report: dict[str, Any]) -> str:
    manifest = report["manifest"]
    execution = manifest["execution"]
    host = report["host"]
    lines = [
        "# VT-Next-4 Paired ABBA Report",
        "",
        f"- Schema: `{report['schema']}`",
        f"- Status: `{report['status']}`",
        f"- Matrix: `{manifest['matrix']}`",
        f"- Blocks per configuration: {execution['blocks']}",
        f"- Warmups per revision: {execution['warmup_per_revision']}",
        f"- Order per block: `{' -> '.join(execution['order'])}`",
        f"- Concurrent benchmarks: {execution['concurrent_benchmarks']}",
        f"- Host: {host['os']} / {host['arch']} / {host['cpu']}",
        f"- CPUs: {host['logical_cpus']} logical, {host['physical_cpus']} physical",
        f"- Memory: {host['memory_bytes']:,} bytes",
        f"- Python: {host['python']}",
        f"- Harness revision: `{report['harness']['revision']}`"
        f" (dirty={report['harness']['dirty']})",
        "",
        "## Revisions",
        "",
        "| Side | Label | Version | Compiler SHA-256 | Stdlib | "
        "Source revision | Dirty |",
        "|---|---|---|---|---|---|---|",
    ]
    for side in ("A", "B"):
        revision = manifest["revisions"][side]
        lines.append(
            "| "
            + " | ".join(
                _md_cell(value)
                for value in (
                    side,
                    revision["label"],
                    revision["version"],
                    revision["compiler_sha256"],
                    revision["std"],
                    revision["source_revision"] or "unknown",
                    revision["source_dirty"],
                )
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Paired Results",
            "",
            "Ratios are candidate B over baseline A. Lower is better for "
            "elapsed time, RSS and latency; higher is better for throughput. "
            "Each block ratio uses the geometric mean of the two ABBA samples "
            "per revision.",
            "",
            "| Configuration | A | B | Status | Complete blocks | "
            "Elapsed B/A [95% CI] | Throughput B/A [95% CI] | "
            "Peak RSS B/A [95% CI] |",
            "|---|---|---|---|---:|---|---|---|",
        ]
    )
    for case in report["cases"]:
        stats = case["statistics"]
        metrics = stats["metrics"] if stats else {}
        blocks = case["blocks"]
        complete_count = sum(1 for block in blocks if block["complete"])
        complete = f"{complete_count}/{len(blocks)}"
        status = case["status"]
        if case.get("reason"):
            status = f"{status}: {case['reason']}"
        lines.append(
            "| "
            + " | ".join(
                _md_cell(value)
                for value in (
                    f"{case['id']} ({_config_label(case['configuration'])})",
                    case["revisions"]["A"]["status"],
                    case["revisions"]["B"]["status"],
                    status,
                    complete,
                    _fmt_ratio(metrics.get("elapsed_ns")),
                    _fmt_ratio(metrics.get("operations_per_second")),
                    _fmt_ratio(metrics.get("peak_rss_bytes")),
                )
            )
            + " |"
        )
    lines.extend(["", "## Failures", ""])
    if report["failures"]:
        lines.extend(
            [
                "| Source | Case | Revision | Phase | Sequence | Block | "
                "Slot | Size | Exit | Reason |",
                "|---|---|---|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        for failure in report["failures"]:
            lines.append(
                "| "
                + " | ".join(
                    _md_cell(value)
                    for value in (
                        failure["source"],
                        failure["case"],
                        failure["revision"],
                        failure["phase"],
                        failure["sequence"],
                        failure["block"],
                        failure["slot"],
                        failure["size"],
                        failure["exit_status"],
                        failure["reason"],
                    )
                )
                + " |"
            )
    else:
        lines.append("No failures recorded.")
    marginal = report["marginal"]
    lines.extend(
        [
            "",
            "## Marginal Task Footprint",
            "",
            f"Method: `{marginal['method']}` with {marginal['workers']} workers "
            f"and {marginal['samples_per_size']} fresh process sample(s) per "
            "size and revision.",
            "",
            f"`B_marginal = {marginal['formula']}`",
            "",
            "`M(N)` is the whole-process `wait4` peak RSS. The ordinary "
            "least-squares slope estimates whole-process marginal RSS per live "
            "task, including population-dependent channel and verification "
            "storage; differencing removes only size-independent overhead such "
            "as fixed scheduler and binary memory. Allocator rounding and "
            "metadata remain in the estimate.",
            "",
            "| Tasks | A peak RSS (B) | B peak RSS (B) |",
            "|---:|---:|---:|",
        ]
    )
    point_maps = {
        side: {
            point["size"]: point["peak_rss_bytes"]
            for point in marginal["revisions"][side]["points"]
        }
        for side in ("A", "B")
    }
    for size in marginal["sizes"]:
        lines.append(
            f"| {size:,} | {_fmt_bytes(point_maps['A'].get(size))} | "
            f"{_fmt_bytes(point_maps['B'].get(size))} |"
        )
    lines.extend(
        [
            "",
            "| Range | Delta tasks | A delta bytes | B delta bytes | "
            "A B_marginal (B/task) | B B_marginal (B/task) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    pair_maps = {
        side: {
            (item["from_size"], item["to_size"]): item
            for item in marginal["revisions"][side]["marginal"]
        }
        for side in ("A", "B")
    }
    for lower, upper in zip(marginal["sizes"], marginal["sizes"][1:]):
        a_pair = pair_maps["A"].get((lower, upper))
        b_pair = pair_maps["B"].get((lower, upper))
        delta_tasks = upper - lower
        lines.append(
            "| "
            + " | ".join(
                _md_cell(value)
                for value in (
                    f"{lower:,} -> {upper:,}",
                    f"{delta_tasks:,}",
                    _fmt_bytes(a_pair["delta_bytes"]) if a_pair else "—",
                    _fmt_bytes(b_pair["delta_bytes"]) if b_pair else "—",
                    _fmt_number(
                        a_pair["b_marginal_bytes_per_task"] if a_pair else None,
                        2,
                    ),
                    _fmt_number(
                        b_pair["b_marginal_bytes_per_task"] if b_pair else None,
                        2,
                    ),
                )
            )
            + " |"
        )
    lines.extend(["", "| Linear fit | A | B |", "|---|---:|---:|"])
    linear = {
        side: marginal["revisions"][side]["linear"] for side in ("A", "B")
    }
    for label, formatter in (
        (
            "Marginal slope (B/task)",
            lambda item: _fmt_number(
                item["b_marginal_bytes_per_task"] if item else None, 2
            ),
        ),
        (
            "Fixed intercept (B)",
            lambda item: _fmt_bytes(
                item["fixed_bytes_intercept"] if item else None
            ),
        ),
        (
            "R²",
            lambda item: _fmt_number(item["r_squared"] if item else None, 4),
        ),
    ):
        lines.append(
            f"| {label} | "
            + " | ".join(formatter(linear[side]) for side in ("A", "B"))
            + " |"
        )
    comparison = marginal["comparison"]
    lines.extend(
        [
            "",
            "Candidate/baseline marginal footprint ratio: "
            f"`{_fmt_number(comparison['candidate_over_baseline'], 4)}`.",
            "",
            "## Accounting Notes",
            "",
            "- The contract requires 10 complete paired blocks. A matrix run "
            "with fewer blocks is a smoke check, not a performance verdict.",
            "- `feature_unavailable` is reserved for a provider absent from a "
            "revision (for example 0.5.1 T1/E1/C1/P1). Supported runs on the "
            "other revision remain recorded as `measured`, and no paired ratio "
            "is fabricated.",
            "- Every executed sample, including warmups and failures, is retained "
            "in `abba-report.json`. Aggregate statistics use only complete ABBA "
            "blocks; any failure makes the runner exit nonzero.",
            "- Allocation counts are not exposed by the current workload output "
            "protocol and are not inferred.",
            "",
        ]
    )
    return "\n".join(lines)


def _write_text(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    validate_report(report)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "abba-report.json"
    md_path = output_dir / "abba-report.md"
    json_text = (
        json.dumps(report, indent=2, allow_nan=False, ensure_ascii=False) + "\n"
    )
    markdown = render_markdown(report)
    _write_text(json_path, json_text)
    _write_text(md_path, markdown)
    return json_path, md_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
        validate_report(report)
        output_dir = args.output_dir or args.report.parent
        json_path, md_path = write_report(report, output_dir)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"abba_report: {exc}", file=sys.stderr)
        return 2
    print(f"{json_path}\n{md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
