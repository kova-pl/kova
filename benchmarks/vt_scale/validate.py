"""Validate a vt_scale v1 report, including every measured round."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from functools import lru_cache
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.dont_write_bytecode = True
from benchmark_discipline import (
    abba_schedule,
    ensure_unique_profiles,
    verify_stdout_sha256,
)

SCHEMA = json.loads((HERE / "schema.json").read_text(encoding="utf-8"))
LATENCY = {"L1", "I1", "I2", "M1", "M2", "C1", "T1", "E1"}
EXTRA = {
    "S1": ["teardown_ns"],
    "S2": ["teardown_ns"],
    "W1": ["steals"],
    "M1": ["enqueue_ns", "empty_polls"],
    "C1": ["spares_observed", "recovery_ns"],
    "E1": ["misses", "background_completed"],
    "P1": ["policy_calls"],
}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def shape(value, spec, path="$"):
    """Check the small subset of Draft 2020-12 used by schema.json, offline."""
    if "$ref" in spec:
        spec = SCHEMA["$defs"][spec["$ref"].split("/")[-1]]
    if "const" in spec:
        check(type(value) is type(spec["const"]) and value == spec["const"], path)
    if "enum" in spec:
        check(value in spec["enum"], path)
    if "type" not in spec:
        return
    types = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
    kind = {
        int: "integer",
        str: "string",
        list: "array",
        dict: "object",
        float: "number",
        bool: "boolean",
        type(None): "null",
    }.get(type(value))
    check(kind in types or (kind == "integer" and "number" in types), path)
    if kind == "object":
        rules = spec.get("properties", {})
        required = spec.get("required", [])
        if "if" in spec:
            branch = spec["then" if value.get("status") == "ok" else "else"]
            required = required + branch["required"]
            if value.get("status") == "ok":
                check(value.get("raw_rounds"), path + ".raw_rounds")
        check(len(value) >= spec.get("minProperties", 0), path)
        for key in required:
            check(key in value, f"missing {path}.{key}")
        for key, item in value.items():
            rule = rules.get(key, spec.get("additionalProperties", {}))
            check(rule is not False, f"unexpected {path}.{key}")
            shape(item, rule, f"{path}.{key}")
    elif kind == "array":
        check(
            spec.get("minItems", 0) <= len(value) <= spec.get("maxItems", math.inf),
            path,
        )
        for i, item in enumerate(value):
            shape(item, spec.get("items", {}), f"{path}[{i}]")
        if spec.get("uniqueItems"):
            check(len(set(value)) == len(value), path)
    elif kind == "string":
        check(len(value) >= spec.get("minLength", 0), path)
        if "pattern" in spec:
            check(re.fullmatch(spec["pattern"], value), path)
    elif kind in ("integer", "number"):
        check(
            math.isfinite(value)
            and value >= spec.get("minimum", -math.inf)
            and value > spec.get("exclusiveMinimum", -math.inf),
            path,
        )


def schedule(profiles, rounds):
    if len(profiles) == 1:
        return profiles * rounds
    return abba_schedule(*ensure_unique_profiles(profiles), rounds)


@lru_cache(None)
def expected(workload, n):
    if workload != "W1":
        return n * (n + 1) // 2
    # Evaluate the affine recurrence independently of the timed loop.
    a, b = 1, 0
    for _ in range(512):
        a, b = 17 * a % 1000003, (17 * b + 3) % 1000003
    return sum((a * i + b) % 1000003 for i in range(1, n + 1))


def verification(workload, submitted, completed, checksum):
    check(completed == submitted, f"{workload}: incomplete {completed}/{submitted}")
    check(checksum == expected(workload, submitted), f"{workload}: checksum {checksum}")
    digest = verify_stdout_sha256(f"{completed} {checksum}\n")
    return {
        "submitted": submitted,
        "completed": completed,
        "checksum": checksum,
        "valid": True,
        "failures": 0,
        "sha256": digest,
    }


def metrics(workload, n, elapsed, rss, cpu, extra, samples):
    check(elapsed > 0 and rss > 0, "invalid clock or RSS")
    names = EXTRA.get(workload, [])
    check(len(extra) == len(names), "unexpected probe fields")
    check(
        all(x >= 0 for x in extra) and all(x >= 0 for x in samples),
        "negative observation",
    )
    result = dict(zip(names, extra))
    result.update(
        elapsed_ns=elapsed,
        peak_rss_bytes=rss,
        cpu_ns=cpu,
        operations_per_second=n * 1e9 / elapsed,
    )
    check(len(samples) == (n if workload in LATENCY else 0), "wrong sample count")
    if samples:
        ordered = sorted(samples)
        for label, permille in (("p50_ns", 500), ("p99_ns", 990), ("p999_ns", 999)):
            result[label] = ordered[(permille * n + 999) // 1000 - 1]
    if workload == "S1":
        check(result.pop("teardown_ns") == 0, "unexpected barrier")
    if workload == "S2":
        check(0 < result["teardown_ns"] <= elapsed, "invalid teardown")
        result["bytes_per_live_task"] = rss / n
    if workload == "W1":
        result["steals_per_second"] = result["steals"] * 1e9 / elapsed
    if workload == "M1":
        check(0 < result["enqueue_ns"] <= elapsed, "invalid enqueue window")
        result["enqueues_per_second"] = n * 1e9 / result["enqueue_ns"]
    if workload == "C1":
        check(result["spares_observed"] <= 1, "spare count")
    if workload == "P1":
        result["ns_per_selection"] = elapsed / n
    if workload == "E1":
        check(result["background_completed"] == (n + 3) // 4, "background count")
        check(result["misses"] == sum(t > 0 for t in samples), "deadline misses")
        result["miss_ratio"] = result["misses"] / n
    return result


def parse_round(workload, cfg, stdout, rss, cpu, position):
    lines = stdout.splitlines()
    check(lines and lines[0].startswith("result "), "missing probe output")
    elapsed, completed, checksum, *extra = map(int, lines[0].split()[1:])
    n = cfg["size"] * cfg["requests"]
    samples = list(map(int, lines[1:]))
    return {
        "position": position,
        "latencies_ns": samples,
        "verification": verification(workload, n, completed, checksum),
        "metrics": metrics(workload, n, elapsed, rss, cpu, extra, samples),
    }


def scaling(cases, assign=False):
    rates = {}
    for case in cases:
        if case["workload"] == "W1":
            cfg = case["configuration"]
            for name, row in case["results"].items():
                if row["status"] == "ok":
                    rate = median(
                        r["metrics"]["operations_per_second"] for r in row["raw_rounds"]
                    )
                    rates[name, cfg["size"], cfg["workers"]] = (rate, row)
    for (name, size, workers), (rate, row) in rates.items():
        if (name, size, 1) in rates:
            efficiency = rate / (rates[name, size, 1][0] * workers)
            if assign:
                row["scaling_efficiency"] = efficiency
            check(row.get("scaling_efficiency") == efficiency, "invalid W1 efficiency")


def validate(report):
    shape(report, SCHEMA)
    plan = report["plan"]
    order = schedule(plan["profiles"], plan["rounds"])
    seen = set()
    for case in report["cases"]:
        w, cfg = case["workload"], case["configuration"]
        check(set(case["results"]) == set(plan["profiles"]), "profile mismatch")
        key = w, json.dumps(cfg, sort_keys=True)
        check(key not in seen, "duplicate configuration")
        seen.add(key)
        check(
            cfg["size"] <= (10000 if w in ("I1", "I2") else 1000000),
            "size exceeds suite limit",
        )
        check(
            cfg["workers"] <= 32 and cfg["requests"] <= 100,
            "invalid worker or request count",
        )
        check(cfg["mode"] in ("ws", "tpc"), "unknown scheduler mode")
        if cfg["mode"] == "tpc":
            check(
                w in ("L1", "T1") and cfg["shards"] == cfg["workers"],
                "invalid shard count",
            )
        else:
            check(cfg["shards"] == 0, "unexpected shards")
        if w == "L1":
            check(cfg["workers"] in (1, 2) and cfg["shards"] in (0, 2), "L1 placement")
        if w in ("M1", "E1", "C1"):
            check(cfg["workers"] == 1, "single consumer required")
        if w in ("M1", "M2"):
            check(1 <= cfg["producers"] <= 32, "invalid producer count")
        else:
            check(cfg["producers"] == 0, "unexpected producers")
        policies = {"P1": ("default", "custom", "batch"), "E1": ("edf",)}
        check(cfg["policy"] in policies.get(w, ("default",)), "invalid policy")
        check(cfg["payload_bytes"] == (32 if w in ("I1", "I2") else 0), "payload")
        check(cfg["channel_capacity"] == int(w == "L1"), "channel capacity")
        check(w in ("I1", "I2") or cfg["requests"] == 1, "requests")
        for profile, result in case["results"].items():
            raw = result["raw_rounds"]
            if result["status"] == "ok":
                if profile != "kova":
                    check(
                        w in ("S1", "S2", "I1") or (w == "L1" and cfg["workers"] == 1),
                        "unmatched adapter",
                    )
                check(profile in report["tools"], "missing tool provenance")
                if profile == "kova":
                    check(
                        report["tools"][profile].get("runtime_archives"),
                        "missing runtime hashes",
                    )
                check(len(raw) == plan["rounds"], "missing rounds")
            if result["status"] == "skipped":
                check(not raw, "skipped measurement")
            positions = [i for i, p in enumerate(order) if p == profile]
            check(
                [r["position"] for r in raw] == positions[: len(raw)],
                "invalid ABBA order",
            )
            for r in raw:
                v, m = r["verification"], r["metrics"]
                n = cfg["size"] * cfg["requests"]
                check(
                    v == verification(w, n, v["completed"], v["checksum"]),
                    "verification mismatch",
                )
                if w == "P1":
                    calls = {"default": 0, "custom": 1, "batch": 2}[cfg["policy"]]
                    check(m.get("policy_calls") == n * calls, "policy call count")
                extra = [0] if w == "S1" else [m.get(k) for k in EXTRA.get(w, [])]
                check(all(type(x) is int for x in extra), "missing probe counters")
                check(
                    m
                    == metrics(
                        w,
                        n,
                        m["elapsed_ns"],
                        m["peak_rss_bytes"],
                        m["cpu_ns"],
                        extra,
                        r["latencies_ns"],
                    ),
                    "metric mismatch",
                )
    scaling(report["cases"])
    return report


def read(path):
    return validate(json.loads(Path(path).read_text(encoding="utf-8")))


def write(path, data):
    with Path(path).open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report")
    args = parser.parse_args()
    try:
        print(f"valid: {len(read(args.report)['cases'])} cases")
    except (ValueError, OSError, OverflowError) as exc:
        parser.error(str(exc))
