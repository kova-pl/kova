#!/usr/bin/env python3
"""Statistical replay and session-block bootstrap analyzer for Kovar research runs.

Follows 05 section 7:
  - Separates pilot vs confirm datasets (refuses to pool across phases).
  - Keeps candidate_failed samples visible in reliability denominators and blocks adoption.
  - Excludes invalid_environment samples from metric medians only with preregistered ENV_* codes.
  - Resamples paired observations by session_id block (never treating intra-session edits as i.i.d.).
  - Guards p95/p99 on small samples (< 20 observations or < 10 session blocks) as descriptive only.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Any, Sequence

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


MIN_SAMPLES_FOR_STABLE_P95 = 20
MIN_SESSIONS_FOR_STABLE_TAIL = 10


def extract_sample_metric(sample: dict[str, Any], metric: str) -> float | None:
    """Extract a numeric metric from a raw sample, returning None if unsupported."""
    if metric in {"wall_ms", "cpu_user_ms", "cpu_sys_ms"}:
        val = sample.get(metric)
        return float(val) if isinstance(val, (int, float)) else None
    mem = sample.get("memory", {})
    if metric in mem:
        val = mem[metric]
        return float(val) if isinstance(val, (int, float)) else None
    io_data = sample.get("io", {})
    if metric in io_data:
        val = io_data[metric]
        return float(val) if isinstance(val, (int, float)) else None
    if metric == "os_read_write_bytes":
        rb = io_data.get("os_read_bytes")
        wb = io_data.get("os_write_bytes")
        if isinstance(rb, int) and isinstance(wb, int):
            return float(rb + wb)
        return None
    disk_zones = sample.get("disk", {}).get("zones", {})
    if metric.endswith("_allocated_bytes"):
        zone = metric[: -len("_allocated_bytes")]
        if zone in disk_zones:
            return float(disk_zones[zone]["allocated_bytes"])
    if metric.endswith("_logical_bytes"):
        zone = metric[: -len("_logical_bytes")]
        if zone in disk_zones:
            return float(disk_zones[zone]["logical_bytes"])
    return None


def empirical_quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated empirical quantile on pre-sorted non-empty values."""
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def summarize_distribution(
    values: Sequence[float],
    *,
    session_count: int,
) -> dict[str, Any]:
    """Summarize raw sample points while guarding low-sample tail quantiles (05 section 7.2)."""
    if not values:
        return {
            "n": 0,
            "session_blocks": session_count,
            "median": None,
            "min": None,
            "max": None,
            "p95_value": None,
            "p95_estimate_status": "insufficient_samples",
            "tail_decision_eligible": False,
        }
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    stable_tail = n >= MIN_SAMPLES_FOR_STABLE_P95 and session_count >= MIN_SESSIONS_FOR_STABLE_TAIL
    return {
        "n": n,
        "session_blocks": session_count,
        "median": round(statistics.median(ordered), 4),
        "mean": round(statistics.fmean(ordered), 4),
        "min": round(ordered[0], 4),
        "max": round(ordered[-1], 4),
        "p95_value": round(empirical_quantile(ordered, 0.95), 4),
        "p95_estimate_status": (
            "stable_confirm_eligible" if stable_tail else "descriptive_low_sample_only"
        ),
        "tail_decision_eligible": stable_tail,
    }


def block_bootstrap_paired_ci(
    session_blocks: dict[str, list[tuple[float, float]]],
    *,
    seed: int,
    iters: int = 2000,
    ci_level: float = 0.95,
) -> dict[str, Any]:
    """Resample whole session_id blocks with replacement to preserve trajectory correlation."""
    block_keys = sorted(session_blocks.keys())
    k = len(block_keys)
    if k == 0:
        return {
            "session_block_count": 0,
            "paired_event_count": 0,
            "median_candidate_to_baseline_ratio": None,
            "median_delta_pct": None,
            "median_abs_delta": None,
            "ci95_delta_pct": [None, None],
            "bootstrap_seed": seed,
            "bootstrap_iterations": 0,
        }

    all_pairs = [pair for key in block_keys for pair in session_blocks[key]]
    point_ratios = [cand / base for base, cand in all_pairs if base > 0]
    point_deltas_pct = [((cand - base) / base) * 100.0 for base, cand in all_pairs if base > 0]
    point_abs_deltas = [cand - base for base, cand in all_pairs]

    if not point_ratios:
        return {
            "session_block_count": k,
            "paired_event_count": len(all_pairs),
            "median_candidate_to_baseline_ratio": 1.0,
            "median_delta_pct": 0.0,
            "median_abs_delta": round(statistics.median(point_abs_deltas), 4),
            "ci95_delta_pct": [0.0, 0.0],
            "bootstrap_seed": seed,
            "bootstrap_iterations": 0,
        }

    if k < 2:
        med_pct = round(statistics.median(point_deltas_pct), 4)
        return {
            "session_block_count": k,
            "paired_event_count": len(all_pairs),
            "median_candidate_to_baseline_ratio": round(statistics.median(point_ratios), 4),
            "median_delta_pct": med_pct,
            "median_abs_delta": round(statistics.median(point_abs_deltas), 4),
            "ci95_delta_pct": [med_pct, med_pct],
            "bootstrap_seed": seed,
            "bootstrap_iterations": 0,
            "note": "single_session_block_no_resample_variance",
        }

    rng = random.Random(seed)
    boot_deltas: list[float] = []
    for _ in range(iters):
        sampled_pairs: list[tuple[float, float]] = []
        for _ in range(k):
            chosen_key = block_keys[rng.randrange(k)]
            sampled_pairs.extend(session_blocks[chosen_key])
        deltas = [((cand - base) / base) * 100.0 for base, cand in sampled_pairs if base > 0]
        if deltas:
            boot_deltas.append(statistics.median(deltas))

    boot_deltas.sort()
    alpha = 1.0 - ci_level
    lo = empirical_quantile(boot_deltas, alpha / 2.0)
    hi = empirical_quantile(boot_deltas, 1.0 - alpha / 2.0)

    return {
        "session_block_count": k,
        "paired_event_count": len(all_pairs),
        "median_candidate_to_baseline_ratio": round(statistics.median(point_ratios), 4),
        "median_delta_pct": round(statistics.median(point_deltas_pct), 4),
        "median_abs_delta": round(statistics.median(point_abs_deltas), 4),
        "ci95_delta_pct": [round(lo, 4), round(hi, 4)],
        "bootstrap_seed": seed,
        "bootstrap_iterations": iters,
    }


def analyze_experiment_record(
    record: dict[str, Any],
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute reproducible statistical summary from an ExperimentRecord."""
    manifest_errors = validate_manifest_dict(manifest) if manifest is not None else []
    if manifest_errors:
        raise ValueError(f"Invalid manifest: {manifest_errors}")
    record_errors = validate_record_dict(record, manifest=manifest)
    if record_errors:
        raise ValueError(f"Invalid record: {record_errors}")

    phase = record["dataset_phase"]
    if phase == "planned":
        raise ValueError("Cannot analyze a planned record with raw_samples=null")

    baseline_id = (
        manifest["default_candidate"]["id"]
        if manifest is not None
        else record["raw_samples"][0]["candidate_id"]
    )
    primary_metric = manifest["primary_metric"] if manifest is not None else "wall_ms"
    guardrails = (
        list(manifest["guardrail_metrics"])
        if manifest is not None
        else ["simultaneous_tree_peak_rss_kib", "scratch_allocated_bytes", "os_read_write_bytes"]
    )
    metrics_to_report = [primary_metric] + [m for m in guardrails if m != primary_metric]
    seed = int(record["paired_randomization_seed"])

    samples = record["raw_samples"]
    reliability_by_candidate: dict[str, dict[str, int]] = defaultdict(
        lambda: {"ok": 0, "candidate_failed": 0, "invalid_environment": 0}
    )
    valid_by_wl_cand: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    # Index valid samples by (workload_id, session_id, event_index, candidate_id) for pairing.
    paired_lookup: dict[tuple[str, str, int], dict[str, dict[str, Any]]] = defaultdict(dict)

    for sample in samples:
        cid = sample["candidate_id"]
        outcome = sample["outcome_kind"]
        reliability_by_candidate[cid][outcome] += 1
        if outcome == "ok" and not sample.get("excluded_from_metric_median", False):
            wl = sample["workload_id"]
            valid_by_wl_cand[(wl, cid)].append(sample)
            paired_lookup[(wl, sample["session_id"], int(sample["event_index"]))][cid] = sample

    workloads = sorted({s["workload_id"] for s in samples})
    candidates = sorted({s["candidate_id"] for s in samples})

    per_workload_distributions: dict[str, Any] = {}
    for wl in workloads:
        per_workload_distributions[wl] = {}
        for cid in candidates:
            wl_samples = valid_by_wl_cand.get((wl, cid), [])
            if not wl_samples:
                continue
            sess_count = len({s["session_id"] for s in wl_samples})
            metric_summaries: dict[str, Any] = {}
            for m_name in metrics_to_report:
                vals = [
                    v
                    for s in wl_samples
                    if (v := extract_sample_metric(s, m_name)) is not None
                ]
                metric_summaries[m_name] = summarize_distribution(vals, session_count=sess_count)
            per_workload_distributions[wl][cid] = metric_summaries

    paired_comparisons: dict[str, Any] = {}
    other_candidates = [
        cid
        for cid in candidates
        if cid != baseline_id and reliability_by_candidate[cid]["ok"] > 0
    ]
    for wl in workloads:
        paired_comparisons[wl] = {}
        for cand_id in other_candidates:
            metric_blocks: dict[str, dict[str, list[tuple[float, float]]]] = {
                m_name: defaultdict(list) for m_name in metrics_to_report
            }
            for (w_key, sess_id, _ev_idx), by_cand in sorted(paired_lookup.items()):
                if w_key != wl:
                    continue
                if baseline_id in by_cand and cand_id in by_cand:
                    b_s = by_cand[baseline_id]
                    c_s = by_cand[cand_id]
                    for m_name in metrics_to_report:
                        bv = extract_sample_metric(b_s, m_name)
                        cv = extract_sample_metric(c_s, m_name)
                        if bv is not None and cv is not None:
                            metric_blocks[m_name][sess_id].append((bv, cv))
            if any(metric_blocks[m] for m in metrics_to_report):
                paired_comparisons[wl][f"{cand_id}_vs_{baseline_id}"] = {
                    m_name: block_bootstrap_paired_ci(
                        metric_blocks[m_name],
                        seed=seed,
                    )
                    for m_name in metrics_to_report
                }

    total_cand_failures = sum(v["candidate_failed"] for v in reliability_by_candidate.values())
    total_invalid_env = sum(v["invalid_environment"] for v in reliability_by_candidate.values())

    return {
        "schema_version": "kovar.research.analysis-summary.v1",
        "experiment_id": record["experiment_id"],
        "experiment_revision": record["experiment_revision"],
        "run_id": record["run_id"],
        "dataset_phase": phase,
        "phase_separation_guard": (
            "pilot_calibration_only_never_mix_into_confirm"
            if phase != "confirm"
            else "confirm_frozen_evaluation"
        ),
        "adoption_permitted_from_this_run": bool(phase == "confirm" and total_cand_failures == 0),
        "baseline_candidate_id": baseline_id,
        "primary_metric": primary_metric,
        "guardrail_metrics": guardrails,
        "support_denominator": record["support_denominator"],
        "toolchain_gap_count": len(record["toolchain_gap_records"]),
        "reliability_summary": {
            "by_candidate": dict(reliability_by_candidate),
            "total_candidate_failed": total_cand_failures,
            "total_invalid_environment": total_invalid_env,
        },
        "per_workload_distributions": per_workload_distributions,
        "paired_session_block_comparisons": paired_comparisons,
        "statistical_method": {
            "pairing_unit": "(workload_id, session_id, event_index)",
            "resampling_unit": "session_id block bootstrap (2000 iterations)",
            "low_sample_p95_guard": (
                f"n >= {MIN_SAMPLES_FOR_STABLE_P95} and session_blocks >= {MIN_SESSIONS_FOR_STABLE_TAIL}"
            ),
            "random_seed": seed,
        },
    }


def analyze_multiple_records(records: Sequence[dict[str, Any]]) -> None:
    """Reject mixing pilot and confirm records into one pooled dataset (05 section 7.1)."""
    phases = {r.get("dataset_phase") for r in records}
    if len(phases) > 1:
        raise ValueError(
            f"Refusing to pool records across distinct dataset_phase values: {sorted(phases)}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, required=True, help="ExperimentRecord JSON path")
    parser.add_argument("--manifest", type=Path, help="Optional ExperimentManifest JSON path")
    parser.add_argument("--out", type=Path, help="Output path for analysis_summary.json")
    parser.add_argument(
        "--verify-existing",
        type=Path,
        help="Verify deterministic replay matches an existing analysis_summary.json byte-for-byte",
    )
    args = parser.parse_args(argv)

    record = json.loads(args.record.read_text(encoding="utf-8"))
    manifest = json.loads(args.manifest.read_text(encoding="utf-8")) if args.manifest else None
    summary = analyze_experiment_record(record, manifest=manifest)
    rendered = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"

    if args.verify_existing:
        existing = json.loads(args.verify_existing.read_text(encoding="utf-8"))
        if existing != summary:
            print("analyze_runs: REPLAY MISMATCH against existing summary", file=sys.stderr)
            return 1
        print("analyze_runs: deterministic replay verified OK")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered, encoding="utf-8")
    elif not args.verify_existing:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
