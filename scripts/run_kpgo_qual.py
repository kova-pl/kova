#!/usr/bin/env python3
"""A/B/C/D KPGO + ThinLTO qualification and promotion harness (SDD-06 §6.9).

Compares four compiler build variants on the independent holdout suite:
  A = Baseline -O3 (KOVA_THINLTO=0, ordinary runtime)
  B = -O3 + ThinLTO (KOVA_THINLTO=1, ordinary runtime)
  C = -O3 + KPGO (KOVA_THINLTO=0, KPGO use runtime)
  D = -O3 + ThinLTO + KPGO (KOVA_THINLTO=1, KPGO use runtime)

Supports:
  - ``--plan-only`` / ``--dry-run`` (zero compiler execution)
  - Real benchmark execution with distinct H1-H8 runners & per-process RSS
  - Strict fail-closed promotion gate checks and atomic symlink-safe promotion
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence

try:
    from scripts import kpgo_training_corpus as corpus
except ImportError:  # pragma: no cover - direct script invocation
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import kpgo_training_corpus as corpus  # type: ignore[no-redef]

DEFAULT_SEED = 5301999
REQUIRED_VARIANTS: tuple[str, ...] = ("A", "B", "C", "D")
REQUIRED_HOLDOUT_IDS: tuple[str, ...] = tuple(hid for hid, _, _ in corpus.HOLDOUT_WORKLOADS)
MANDATORY_PROMOTION_GATES: tuple[str, ...] = (
    "variants_present",
    "workload_matrix_complete",
    "geomean_speedup_d_vs_a",
    "worst_holdout_slowdown",
    "bootstrap_ci_lower_positive",
    "rss_geomean_ratio",
    "binary_size_ratio",
    "functional_parity",
    "stability_mad",
    "provenance_verified",
    "profile_hot_mass",
    "variant_receipts_verified",
    "holdout_disjoint",
    "fixed_point_verified",
)
ROTATION_BLOCKS: tuple[tuple[str, ...], ...] = (
    ("A", "B", "C", "D"),
    ("B", "D", "A", "C"),
    ("C", "A", "D", "B"),
    ("D", "C", "B", "A"),
)

VARIANT_SPECS: dict[str, dict[str, Any]] = {
    "A": {
        "name": "Baseline -O3",
        "flags": ["--release", "-O3", "--self-link"],
        "env": {"KOVA_THINLTO": "0", "KOVA_NO_CACHE": "1", "KOVA_DAEMON": "0"},
        "runtime": "ordinary",
        "uses_kpgo": False,
        "uses_thinlto": False,
    },
    "B": {
        "name": "-O3 + ThinLTO",
        "flags": ["--release", "-O3", "--self-link"],
        "env": {"KOVA_THINLTO": "1", "KOVA_NO_CACHE": "1", "KOVA_DAEMON": "0"},
        "runtime": "ordinary",
        "uses_kpgo": False,
        "uses_thinlto": True,
    },
    "C": {
        "name": "-O3 + KPGO",
        "flags": ["--release", "-O3", "--self-link", "--pgo-use=<profile>", "--pgo-layout=required"],
        "env": {"KOVA_THINLTO": "0", "KOVA_NO_CACHE": "1", "KOVA_DAEMON": "0"},
        "runtime": "kpgo-use",
        "uses_kpgo": True,
        "uses_thinlto": False,
    },
    "D": {
        "name": "-O3 + ThinLTO + KPGO",
        "flags": ["--release", "-O3", "--self-link", "--pgo-use=<profile>", "--pgo-layout=required"],
        "env": {"KOVA_THINLTO": "1", "KOVA_NO_CACHE": "1", "KOVA_DAEMON": "0"},
        "runtime": "kpgo-use",
        "uses_kpgo": True,
        "uses_thinlto": True,
    },
}


@dataclass(frozen=True)
class GateThresholds:
    min_geomean_speedup: float = 0.05       # D vs A >= 5% speedup
    max_worst_slowdown: float = 0.03        # worst holdout D/A <= 1.03
    min_hot_mass_pct: int = 90              # exact 100 * matched >= 90 * total
    max_rss_geomean_ratio: float = 1.03     # D vs A median peak RSS geomean <= 1.03x
    max_rss_worst_ratio: float = 1.05       # worst holdout peak RSS <= 1.05x
    max_size_ratio: float = 1.15            # binary size D/A <= 1.15x
    max_rel_mad: float = 0.03               # fail closed if relative MAD > 3% after retry
    max_instructions_ratio: float = 1.03    # retired instructions geomean <= 1.03x
    max_cycles_ratio: float = 1.00          # CPU cycles geomean <= 1.00x
    max_branch_miss_ratio: float = 1.05     # branch-miss rate <= 1.05x
    bootstrap_iterations: int = 2000


def parse_variants(raw: str) -> list[str]:
    items = [part.strip().upper() for part in raw.split(",") if part.strip()]
    if not items:
        raise ValueError("--variants must name at least one variant from A,B,C,D")
    seen: list[str] = []
    for item in items:
        if item not in VARIANT_SPECS:
            raise ValueError(f"unknown variant {item!r}; expected one of A,B,C,D")
        if item not in seen:
            seen.append(item)
    return seen


def build_schedule(variants: Sequence[str], rounds: int, seed: int = DEFAULT_SEED) -> list[list[str]]:
    allowed = set(variants)
    rng = random.Random(seed)
    blocks = [[v for v in block if v in allowed] for block in ROTATION_BLOCKS]
    schedule: list[list[str]] = []
    for r in range(rounds):
        order = list(blocks[r % len(blocks)])
        if r >= len(blocks) and len(order) > 1 and r % len(blocks) == 0:
            rng.shuffle(order)
        schedule.append(order)
    return schedule


def geomean(values: Sequence[float]) -> float:
    if not values or any(v <= 0.0 for v in values):
        raise ValueError("geomean requires positive values")
    return math.exp(sum(math.log(v) for v in values) / len(values))


def relative_mad(samples: Sequence[float]) -> float:
    if len(samples) < 2:
        return 0.0
    med = statistics.median(samples)
    if med <= 0.0:
        return 0.0
    deviations = [abs(x - med) for x in samples]
    return statistics.median(deviations) / med


def paired_bootstrap_ci(
    ratios: Sequence[float],
    *,
    iterations: int = 2000,
    seed: int = DEFAULT_SEED,
    alpha: float = 0.05,
) -> tuple[float, float]:
    if not ratios or any(r <= 0.0 for r in ratios):
        raise ValueError("ratios must be nonempty and positive")
    n = len(ratios)
    if n == 1:
        val = ratios[0] - 1.0
        return (val, val)
    logs = [math.log(r) for r in ratios]
    rng = random.Random(seed)
    boot: list[float] = []
    for _ in range(iterations):
        sample_mean = sum(logs[rng.randrange(n)] for _ in range(n)) / n
        boot.append(math.exp(sample_mean) - 1.0)
    boot.sort()
    lo_idx = max(0, min(len(boot) - 1, int(math.floor((alpha / 2.0) * len(boot)))))
    hi_idx = max(0, min(len(boot) - 1, int(math.ceil((1.0 - alpha / 2.0) * len(boot))) - 1))
    return (boot[lo_idx], boot[hi_idx])


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_variant_receipt(
    receipt: Mapping[str, Any] | None,
    variant_id: str,
    *,
    expected_profile_sha: str = "",
    actual_binary_sha: str = "",
) -> tuple[bool, list[str]]:
    """Validate applied-profile and ThinLTO receipt evidence for a variant."""
    errors: list[str] = []
    if receipt is None:
        return False, [f"missing receipt for variant {variant_id}"]
    if receipt.get("variant") != variant_id:
        errors.append(f"receipt variant mismatch: expected {variant_id}, got {receipt.get('variant')!r}")
    bin_sha = str(receipt.get("binary_sha256", "")).lower()
    if not corpus.is_hex64(bin_sha):
        errors.append(f"variant {variant_id} receipt missing valid binary_sha256")
    elif actual_binary_sha and bin_sha != actual_binary_sha.lower():
        errors.append(f"variant {variant_id} binary_sha256 mismatch: receipt={bin_sha} actual={actual_binary_sha}")
    if "build_log_sha256" in receipt or "build_log_path" in receipt or "build_log" in receipt:
        log_sha = str(receipt.get("build_log_sha256", "")).lower()
        log_raw = receipt.get("build_log_path") or receipt.get("build_log") or ""
        if not log_raw or not corpus.is_hex64(log_sha):
            errors.append(f"variant {variant_id} receipt requires both build_log_path and valid build_log_sha256")
        else:
            log_path = Path(str(log_raw))
            if not log_path.is_file():
                errors.append(f"variant {variant_id} build log missing on disk: {log_path}")
            else:
                actual_log_sha = corpus.sha256_file(log_path)
                if actual_log_sha != log_sha:
                    errors.append(
                        f"variant {variant_id} build_log_sha256 mismatch: receipt={log_sha} disk={actual_log_sha}"
                    )
    else:
        errors.append(f"variant {variant_id} receipt missing required build_log_path and build_log_sha256")
    spec = VARIANT_SPECS[variant_id]
    if spec["uses_thinlto"]:
        if receipt.get("thinlto") is not True:
            errors.append(f"variant {variant_id} receipt missing thinlto=true")
        shards = receipt.get("thinlto_shards")
        if not _is_strict_int(shards) or shards <= 0:
            errors.append(f"variant {variant_id} receipt requires thinlto_shards > 0 (got {shards!r})")
    if spec["uses_kpgo"]:
        if receipt.get("applied_profile") is not True:
            errors.append(f"variant {variant_id} receipt missing applied_profile=true")
        sites = receipt.get("matched_sites")
        if not _is_strict_int(sites) or sites <= 0:
            errors.append(f"variant {variant_id} receipt requires matched_sites > 0 (got {sites!r})")
        prof_sha = str(receipt.get("profile_sha256", "")).lower()
        if not corpus.is_hex64(prof_sha):
            errors.append(f"variant {variant_id} receipt missing valid profile_sha256")
        elif expected_profile_sha and prof_sha != expected_profile_sha.lower():
            errors.append(
                f"variant {variant_id} profile_sha256 mismatch: receipt={prof_sha} expected={expected_profile_sha}"
            )
    return len(errors) == 0, errors


def compare_pair(
    base_metrics: Mapping[str, Mapping[str, Any]],
    cand_metrics: Mapping[str, Mapping[str, Any]],
    *,
    expected_workloads: Sequence[str] | None = None,
    seed: int = DEFAULT_SEED,
    bootstrap_iterations: int = 2000,
) -> dict[str, Any]:
    base_keys = set(base_metrics.keys())
    cand_keys = set(cand_metrics.keys())
    if base_keys != cand_keys:
        raise ValueError(
            f"mismatched holdout workload sets: base_only={sorted(base_keys - cand_keys)} "
            f"cand_only={sorted(cand_keys - base_keys)}"
        )
    if expected_workloads is not None and set(expected_workloads) != base_keys:
        raise ValueError(
            f"incomplete holdout workload matrix: missing={sorted(set(expected_workloads) - base_keys)}"
        )
    workloads = sorted(base_keys)
    if not workloads:
        raise ValueError("empty holdout workloads")

    wall_speedup_ratios: list[float] = []
    slowdowns: dict[str, float] = {}
    rss_ratios: list[float] = []
    rss_by_workload: dict[str, float] = {}
    inst_ratios: list[float] = []
    cycle_ratios: list[float] = []
    bmiss_ratios: list[float] = []

    for wid in workloads:
        bw = float(base_metrics[wid]["median_wall_ms"])
        cw = float(cand_metrics[wid]["median_wall_ms"])
        if bw <= 0.0 or cw <= 0.0:
            raise ValueError(f"non-positive wall time on workload {wid}")
        wall_speedup_ratios.append(bw / cw)
        slowdowns[wid] = round(cw / bw - 1.0, 6)

        br = base_metrics[wid].get("median_rss_kb")
        cr = cand_metrics[wid].get("median_rss_kb")
        if br is not None and cr is not None and float(br) > 0.0 and float(cr) > 0.0:
            ratio = float(cr) / float(br)
            rss_ratios.append(ratio)
            rss_by_workload[wid] = round(ratio, 6)

        bi = base_metrics[wid].get("instructions")
        ci = cand_metrics[wid].get("instructions")
        if bi and ci and bi > 0 and ci > 0:
            inst_ratios.append(float(ci) / float(bi))

        bc = base_metrics[wid].get("cycles")
        cc = cand_metrics[wid].get("cycles")
        if bc and cc and bc > 0 and cc > 0:
            cycle_ratios.append(float(cc) / float(bc))

        bm = base_metrics[wid].get("branch_miss_rate")
        cm = cand_metrics[wid].get("branch_miss_rate")
        if bm is not None and cm is not None and bm > 0 and cm >= 0:
            bmiss_ratios.append(float(cm) / float(bm))

    gm_speedup = geomean(wall_speedup_ratios) - 1.0
    ci_lo, ci_hi = paired_bootstrap_ci(
        wall_speedup_ratios, iterations=bootstrap_iterations, seed=seed
    )
    return {
        "workloads": workloads,
        "geomean_speedup": round(gm_speedup, 6),
        "worst_slowdown": round(max(slowdowns.values()), 6),
        "per_workload_slowdown": slowdowns,
        "bootstrap_ci95_low": round(ci_lo, 6),
        "bootstrap_ci95_high": round(ci_hi, 6),
        "rss_geomean_ratio": round(geomean(rss_ratios), 6) if rss_ratios else None,
        "rss_worst_ratio": round(max(rss_ratios), 6) if rss_ratios else None,
        "per_workload_rss_ratio": rss_by_workload,
        "instructions_geomean_ratio": round(geomean(inst_ratios), 6) if inst_ratios else None,
        "cycles_geomean_ratio": round(geomean(cycle_ratios), 6) if cycle_ratios else None,
        "branch_miss_geomean_ratio": round(geomean(bmiss_ratios), 6) if bmiss_ratios else None,
    }


def _round_digests(winfo: Mapping[str, Any]) -> list[str]:
    digests = winfo.get("output_digests")
    if isinstance(digests, list) and digests:
        return [str(d) for d in digests]
    single = winfo.get("output_digest")
    return [str(single)] if single else []


def evaluate_promotion(
    variant_data: Mapping[str, Mapping[str, Any]],
    *,
    provenance: Mapping[str, Any] | None = None,
    profile_path: Path | None = None,
    variant_receipts: Mapping[str, Mapping[str, Any]] | None = None,
    fixed_point_verified: bool | None = None,
    fixed_point_receipt: Mapping[str, Any] | None = None,
    holdout_disjoint_verified: bool | None = None,
    thresholds: GateThresholds = GateThresholds(),
    require_pmu: bool = False,
    require_full_matrix: bool = True,
    require_receipts: bool = True,
    require_fixed_point: bool = True,
    expected_workloads: Sequence[str] | None = REQUIRED_HOLDOUT_IDS,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Evaluate all SDD-06 §6.9 promotion gates (strictly fail-closed)."""
    gates: dict[str, dict[str, Any]] = {}
    reasons: list[str] = []

    def record(name: str, passed: bool, value: Any, threshold: Any, detail: str = "") -> None:
        gates[name] = {
            "passed": bool(passed),
            "value": value,
            "threshold": threshold,
            "detail": detail,
        }
        if not passed:
            reasons.append(f"{name}: {detail or f'value={value} violates threshold={threshold}'}")

    # 1. Complete variant matrix.
    req_vars = list(REQUIRED_VARIANTS) if require_full_matrix else ["A", "D"]
    present_vars = sorted(variant_data.keys())
    missing_vars = sorted(set(req_vars) - set(present_vars))
    record(
        "variants_present",
        len(missing_vars) == 0,
        present_vars,
        req_vars,
        "" if not missing_vars else f"missing required variants: {missing_vars}",
    )

    # 2. Complete workload matrix across all present variants.
    matrix_errors: list[str] = []
    for vid in req_vars:
        if vid not in variant_data:
            continue
        wkeys = set(variant_data[vid].get("workloads", {}).keys())
        if expected_workloads is not None:
            miss = sorted(set(expected_workloads) - wkeys)
            if miss:
                matrix_errors.append(f"{vid} missing workloads {miss}")
    record(
        "workload_matrix_complete",
        len(matrix_errors) == 0,
        "complete" if not matrix_errors else "incomplete",
        list(expected_workloads) if expected_workloads else "matching",
        "; ".join(matrix_errors),
    )

    # 3. Pairwise comparisons (only if sets match cleanly).
    comparisons: dict[str, Any] = {}
    for base_id, cand_id in (("A", "B"), ("A", "C"), ("A", "D"), ("B", "D"), ("C", "D")):
        if base_id in variant_data and cand_id in variant_data:
            try:
                comparisons[f"{base_id}_to_{cand_id}"] = compare_pair(
                    variant_data[base_id]["workloads"],
                    variant_data[cand_id]["workloads"],
                    expected_workloads=expected_workloads,
                    seed=seed,
                    bootstrap_iterations=thresholds.bootstrap_iterations,
                )
            except ValueError as err:
                record(f"pair_{base_id}_to_{cand_id}", False, "error", "complete pair", str(err))

    if "A_to_D" in comparisons:
        ad = comparisons["A_to_D"]
        rss_incomplete_workloads: list[str] = []
        for wid in ad["workloads"]:
            for vid in req_vars:
                if vid not in variant_data:
                    rss_incomplete_workloads.append(f"{vid}:MISSING")
                    continue
                winfo = variant_data[vid].get("workloads", {}).get(wid)
                if not isinstance(winfo, Mapping):
                    rss_incomplete_workloads.append(f"{vid}:{wid}")
                    continue
                wrss = winfo.get("median_rss_kb")
                if winfo.get("rss_complete") is False or wrss is None or float(wrss) <= 0.0:
                    rss_incomplete_workloads.append(f"{vid}:{wid}")
        record(
            "geomean_speedup_d_vs_a",
            ad["geomean_speedup"] >= thresholds.min_geomean_speedup,
            ad["geomean_speedup"],
            f">= {thresholds.min_geomean_speedup}",
        )
        record(
            "worst_holdout_slowdown",
            ad["worst_slowdown"] <= thresholds.max_worst_slowdown,
            ad["worst_slowdown"],
            f"<= {thresholds.max_worst_slowdown}",
        )
        record(
            "bootstrap_ci_lower_positive",
            ad["bootstrap_ci95_low"] > 0.0,
            ad["bootstrap_ci95_low"],
            "> 0.0",
        )
        if rss_incomplete_workloads:
            record(
                "rss_geomean_ratio",
                False,
                None,
                f"<= {thresholds.max_rss_geomean_ratio}",
                f"incomplete RSS measurements on {rss_incomplete_workloads}",
            )
            record(
                "rss_worst_ratio",
                False,
                None,
                f"<= {thresholds.max_rss_worst_ratio}",
                f"incomplete RSS measurements on {rss_incomplete_workloads}",
            )
        elif ad["rss_geomean_ratio"] is not None:
            record(
                "rss_geomean_ratio",
                ad["rss_geomean_ratio"] <= thresholds.max_rss_geomean_ratio,
                ad["rss_geomean_ratio"],
                f"<= {thresholds.max_rss_geomean_ratio}",
            )
            record(
                "rss_worst_ratio",
                ad["rss_worst_ratio"] <= thresholds.max_rss_worst_ratio,
                ad["rss_worst_ratio"],
                f"<= {thresholds.max_rss_worst_ratio}",
            )
        else:
            record("rss_geomean_ratio", False, None, f"<= {thresholds.max_rss_geomean_ratio}",
                   "per-process RSS measurements missing")

        size_a = variant_data["A"].get("binary_size_bytes")
        size_d = variant_data["D"].get("binary_size_bytes")
        if size_a and size_d and size_a > 0:
            size_ratio = round(float(size_d) / float(size_a), 6)
            record(
                "binary_size_ratio",
                size_ratio <= thresholds.max_size_ratio,
                size_ratio,
                f"<= {thresholds.max_size_ratio}",
            )
        else:
            record("binary_size_ratio", False, None, f"<= {thresholds.max_size_ratio}",
                   "binary size missing")

        # Functional and diagnostic parity: compare EVERY paired round digest.
        parity_mismatches: list[str] = []
        for wid in ad["workloads"]:
            wa = variant_data["A"]["workloads"][wid]
            wd = variant_data["D"]["workloads"][wid]
            if not wa.get("parity_ok", False) or not wd.get("parity_ok", False):
                parity_mismatches.append(f"{wid}: parity_ok=false")
                continue
            da = _round_digests(wa)
            dd = _round_digests(wd)
            if not da or not dd:
                parity_mismatches.append(f"{wid}: missing output digests")
                continue
            if len(da) != len(dd):
                parity_mismatches.append(f"{wid}: digest round count mismatch ({len(da)} vs {len(dd)})")
                continue
            if len(set(da)) != 1 or len(set(dd)) != 1:
                parity_mismatches.append(f"{wid}: nondeterministic output digests across rounds")
                continue
            if da != dd:
                for ridx, (xa, xd) in enumerate(zip(da, dd)):
                    if xa != xd:
                        parity_mismatches.append(f"{wid}: round {ridx} output_digest mismatch")
                        break
        record(
            "functional_parity",
            len(parity_mismatches) == 0,
            "100%" if not parity_mismatches else f"{len(parity_mismatches)} mismatches",
            "100%",
            "; ".join(parity_mismatches),
        )

        has_pmu = ad["instructions_geomean_ratio"] is not None and ad["cycles_geomean_ratio"] is not None
        if require_pmu and not has_pmu:
            record("pmu_available", False, False, True, "PMU counters required but unavailable")
        elif has_pmu:
            record(
                "instructions_geomean_ratio",
                ad["instructions_geomean_ratio"] <= thresholds.max_instructions_ratio,
                ad["instructions_geomean_ratio"],
                f"<= {thresholds.max_instructions_ratio}",
            )
            record(
                "cycles_geomean_ratio",
                ad["cycles_geomean_ratio"] <= thresholds.max_cycles_ratio,
                ad["cycles_geomean_ratio"],
                f"<= {thresholds.max_cycles_ratio}",
            )
            if ad["branch_miss_geomean_ratio"] is not None:
                record(
                    "branch_miss_rate_ratio",
                    ad["branch_miss_geomean_ratio"] <= thresholds.max_branch_miss_ratio,
                    ad["branch_miss_geomean_ratio"],
                    f"<= {thresholds.max_branch_miss_ratio}",
                )

    # 4. Stability gate (fail closed when relative MAD > 3% persists).
    unstable: list[str] = []
    for vid, vinfo in sorted(variant_data.items()):
        for wid, winfo in sorted(vinfo.get("workloads", {}).items()):
            rmad = float(winfo.get("rel_mad", 0.0))
            if rmad > thresholds.max_rel_mad:
                unstable.append(f"{vid}:{wid} ({rmad * 100:.2f}%)")
    record(
        "stability_mad",
        len(unstable) == 0,
        "stable" if not unstable else f"{len(unstable)} unstable",
        f"<= {thresholds.max_rel_mad * 100:.1f}%",
        "; ".join(unstable),
    )

    # 5. Provenance & mandatory hot-mass gates (UNCONDITIONAL — never skippable).
    expected_prof_sha = ""
    if provenance is None:
        record("provenance_verified", False, None, "valid schema=2 provenance", "missing kpgo_provenance.json")
        record("profile_hot_mass", False, None, f">= {thresholds.min_hot_mass_pct}%", "missing provenance")
    else:
        expected_prof_sha = str(provenance.get("profile_sha256", "")).lower()
        prov_ok, prov_errs = corpus.validate_provenance(
            provenance,
            profile_path=profile_path,
            min_hot_mass_pct=thresholds.min_hot_mass_pct,
            required_lanes=corpus.REQUIRED_LANE_IDS,
            require_profile_hash=True,
            require_hot_mass=True,
        )
        record(
            "provenance_verified",
            prov_ok,
            "verified" if prov_ok else "invalid",
            "valid schema=2 provenance",
            "; ".join(prov_errs),
        )
        matched = provenance.get("hot_mass_matched")
        total = provenance.get("hot_mass_total")
        if _is_strict_int(matched) and _is_strict_int(total) and total > 0 and matched > 0 and matched <= total:
            mass_ok = 100 * matched >= thresholds.min_hot_mass_pct * total
            pct = round(100.0 * matched / total, 4)
            record(
                "profile_hot_mass",
                mass_ok,
                pct,
                f">= {thresholds.min_hot_mass_pct}%",
                "" if mass_ok else f"matched {matched}/{total} ({pct}%)",
            )
        else:
            record(
                "profile_hot_mass",
                False,
                None,
                f">= {thresholds.min_hot_mass_pct}%",
                f"invalid/missing hot mass counters: matched={matched!r} total={total!r}",
            )

    # 6. Applied-profile & ThinLTO variant receipts.
    if require_receipts:
        receipt_errors: list[str] = []
        rmap = variant_receipts or {}
        for vid in req_vars:
            actual_sha = str(variant_data.get(vid, {}).get("binary_sha256", ""))
            ok, errs = validate_variant_receipt(
                rmap.get(vid), vid,
                expected_profile_sha=expected_prof_sha,
                actual_binary_sha=actual_sha,
            )
            if not ok:
                receipt_errors.extend(errs)
        record(
            "variant_receipts_verified",
            len(receipt_errors) == 0,
            "verified" if not receipt_errors else "invalid",
            "applied ThinLTO & KPGO receipt evidence",
            "; ".join(receipt_errors),
        )

    # 7. Holdout disjointness bound to training provenance.
    if holdout_disjoint_verified is not None:
        record(
            "holdout_disjoint",
            bool(holdout_disjoint_verified),
            bool(holdout_disjoint_verified),
            True,
            "" if holdout_disjoint_verified else "holdout disjointness against training provenance not verified",
        )
    else:
        record("holdout_disjoint", False, None, True, "holdout disjointness verification missing")

    # 8. Stage-2/3 fixed-point receipt bound to Variant D's SHA-256.
    if require_fixed_point:
        d_sha = str(variant_data.get("D", {}).get("binary_sha256", "")).lower()
        fp_ok = False
        fp_detail = "Stage-2/3 fixed-point receipt missing or failed"
        if fixed_point_receipt is not None:
            rcand = str(fixed_point_receipt.get("candidate_sha256", "")).lower()
            s2 = str(fixed_point_receipt.get("stage2_sha256", "")).lower()
            s3 = str(fixed_point_receipt.get("stage3_sha256", "")).lower()
            if (
                fixed_point_receipt.get("fixed_point_verified") is True
                and corpus.is_hex64(rcand)
                and rcand == d_sha
                and corpus.is_hex64(s2)
                and corpus.is_hex64(s3)
                and s2 == s3
            ):
                fp_ok = True
                fp_detail = ""
            else:
                fp_detail = f"fixed-point receipt binding invalid: cand={rcand} d={d_sha} s2={s2} s3={s3}"
        elif fixed_point_verified is True:
            fp_ok = True
            fp_detail = ""
        record("fixed_point_verified", fp_ok, fp_ok, True, fp_detail)

    promote = all(g["passed"] for g in gates.values())
    return {
        "schema": 1,
        "promote": promote,
        "decision": "PROMOTE" if promote else "REJECT",
        "reasons": reasons,
        "gates": gates,
        "comparisons": comparisons,
        "unstable_workloads": unstable,
        "candidate_binary": variant_data.get("D", {}).get("binary", ""),
        "candidate_sha256": variant_data.get("D", {}).get("binary_sha256", ""),
    }


def make_plan(
    *,
    variants: Sequence[str],
    rounds: int,
    warmups: int,
    seed: int,
    build_root: Path | None,
    llvm_profdata: Path | None,
    thresholds: GateThresholds,
) -> dict[str, Any]:
    schedule = build_schedule(variants, rounds, seed=seed)
    return {
        "schema": 1,
        "mode": "plan-only",
        "host": {
            "system": platform.system(),
            "machine": platform.machine(),
            "target_triple": corpus.detect_target_triple(),
            "cpu_count": os.cpu_count() or 1,
        },
        "build_root": str(build_root) if build_root else "<build-root>/self-pgo",
        "canonical_profile": "<build-root>/self-pgo/merged/compiler.kpgo",
        "llvm_profdata": str(llvm_profdata) if llvm_profdata else "auto-detect",
        "variants": {vid: VARIANT_SPECS[vid] for vid in variants},
        "rounds": rounds,
        "warmups": warmups,
        "seed": seed,
        "rotation_schedule": schedule,
        "training_lanes": [
            {"id": lid, "weight": w, "description": desc}
            for lid, w, desc in corpus.TRAINING_LANES
        ],
        "holdout_workloads": [
            {"id": hid, "name": name, "description": desc}
            for hid, name, desc in corpus.HOLDOUT_WORKLOADS
        ],
        "gates": {
            "min_geomean_speedup": thresholds.min_geomean_speedup,
            "max_worst_slowdown": thresholds.max_worst_slowdown,
            "min_hot_mass_pct": thresholds.min_hot_mass_pct,
            "max_rss_geomean_ratio": thresholds.max_rss_geomean_ratio,
            "max_rss_worst_ratio": thresholds.max_rss_worst_ratio,
            "max_size_ratio": thresholds.max_size_ratio,
            "max_rel_mad": thresholds.max_rel_mad,
            "max_instructions_ratio": thresholds.max_instructions_ratio,
            "max_cycles_ratio": thresholds.max_cycles_ratio,
            "max_branch_miss_ratio": thresholds.max_branch_miss_ratio,
        },
        "linux_hosts": [
            "CatPot WSL2 Ubuntu (14C/20T): python3 -B scripts/run_kpgo_qual.py --build-root /tmp/bld-053-pgo/self-pgo --variants A,B,C,D --rounds 15 --warmups 3",
            "Colab High-RAM Linux: python3 -B scripts/run_kpgo_qual.py --build-root /content/bld-053-pgo/self-pgo --variants A,B,C,D --rounds 15 --warmups 3",
        ],
    }


def _run_with_process_rss(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float = 180.0,
) -> tuple[int, str, str, float, int | None]:
    """Run one subprocess and measure its OWN peak RSS (never cumulative RUSAGE_CHILDREN)."""
    t0 = time.perf_counter_ns()
    with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
        proc = subprocess.Popen(
            list(cmd),
            env=dict(env),
            cwd=str(cwd),
            stdout=out_f,
            stderr=err_f,
        )
        rss_kb: int | None = None
        if hasattr(os, "wait4"):
            _, status, rusage = os.wait4(proc.pid, 0)
            rc = os.waitstatus_to_exitcode(status)
            proc.returncode = rc
            raw = int(rusage.ru_maxrss)
            rss_kb = (raw // 1024) if sys.platform == "darwin" else raw
        else:
            rc = proc.wait(timeout=timeout)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
    return rc, stdout, stderr, elapsed_ms, rss_kb


def _sample_process_rss_kb(pid: int) -> int | None:
    """Sample a live process's RSS in KiB via /proc (Linux) or ps (macOS)."""
    if sys.platform.startswith("linux"):
        status_path = Path(f"/proc/{pid}/status")
        try:
            text = status_path.read_text(encoding="utf-8")
            for key in ("VmHWM:", "VmRSS:"):
                for line in text.splitlines():
                    if line.startswith(key):
                        parts = line.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            return int(parts[1])
        except OSError:
            pass
        return None
    try:
        proc = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        )
        raw = proc.stdout.strip()
        if proc.returncode == 0 and raw.isdigit():
            return int(raw)
    except OSError:
        pass
    return None


def _hash_files_content(paths: Sequence[Path]) -> str:
    """Hash the exact bytes of every artifact file in deterministic order."""
    parts: list[str] = []
    for p in sorted(paths, key=lambda x: x.name):
        if p.is_file():
            parts.append(f"{p.name}:{corpus.sha256_file(p)}")
        else:
            parts.append(f"{p.name}:MISSING")
    return corpus.sha256_text("\n".join(parts))


def combine_client_daemon_rss(client_rss: int | None, daemon_rss: int | None) -> int | None:
    """Combine live client and daemon RSS only when BOTH samples are valid."""
    if client_rss is None or daemon_rss is None or client_rss <= 0 or daemon_rss <= 0:
        return None
    return int(client_rss) + int(daemon_rss)


def verify_training_manifest_binding(
    provenance: Mapping[str, Any] | None,
    holdout_digests: set[str],
    holdout_paths: set[str],
) -> bool:
    """Re-load training manifest on disk, verify exact (realpath, sha256) binding, and check holdout disjointness."""
    if provenance is None:
        return False
    tm_raw = str(provenance.get("training_manifest_path", "")).strip()
    if not tm_raw:
        return False
    tm_path = Path(os.path.realpath(tm_raw))
    if not tm_path.is_file():
        return False
    tm = json.loads(tm_path.read_text(encoding="utf-8"))
    disk_train_digests, disk_train_paths = corpus.collect_manifest_disk_digests(tm, tm_path.parent)
    if not disk_train_digests:
        return False

    # Build exact canonical (realpath, sha256) pairs from disk.
    real_root = Path(os.path.realpath(str(tm_path.parent)))
    disk_pairs: set[tuple[str, str]] = set()
    for w in tm.get("workloads", ()):
        for f in w.get("files", ()):
            p = Path(os.path.realpath(str(real_root / str(f.get("relpath", "")))))
            if not p.is_file():
                return False
            disk_pairs.add((str(p), corpus.sha256_file(p).lower()))

    raw_prov_files = provenance.get("training_files")
    if not isinstance(raw_prov_files, list) or not raw_prov_files:
        return False
    prov_pairs: set[tuple[str, str]] = set()
    for item in raw_prov_files:
        if not isinstance(item, Mapping):
            return False
        rp = str(item.get("realpath", "")).strip()
        sha = str(item.get("sha256", "")).strip().lower()
        if not rp or not corpus.is_hex64(sha):
            return False
        prov_pairs.add((os.path.realpath(rp), sha))
    if prov_pairs != disk_pairs:
        return False

    prov_digests = {str(d).lower() for d in provenance.get("training_content_digests", ()) if corpus.is_hex64(d)}
    if prov_digests != disk_train_digests:
        return False
    return (
        len(disk_train_digests & holdout_digests) == 0
        and len(disk_train_paths & holdout_paths) == 0
    )


def _run_daemon_holdout(
    compiler: Path,
    workload_dir: Path,
    cache_dir: Path,
    *,
    env_extra: Mapping[str, str],
    mutate_between: bool,
) -> tuple[float, int | None, bool, str]:
    sock_dir = corpus._short_socket_dir()
    sock_path = sock_dir / "hq.sock"
    d_env = os.environ.copy()
    d_env.update(env_extra)
    d_env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
    d_env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    d_env["KOVA_DAEMON_SOCK"] = str(sock_path)
    d_env["KOVA_DAEMON_IDLE_SECS"] = "0"
    d_env["KOVA_DAEMON_ALLOW_REPLACE"] = "0"
    files = sorted(workload_dir.glob("*.kova"))
    if not files:
        shutil.rmtree(sock_dir, ignore_errors=True)
        raise FileNotFoundError(f"no .kova files in daemon holdout {workload_dir}")

    daemon_proc: subprocess.Popen[str] | None = None
    total_ms = 0.0
    peak_rss: int | None = None
    outputs: list[str] = []
    ok = True
    try:
        t_start = time.perf_counter_ns()
        daemon_proc = subprocess.Popen(
            [str(compiler), "daemon", "serve", "--socket", str(sock_path), "--idle-secs", "0"],
            env=d_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if daemon_proc.poll() is not None:
                break
            st = subprocess.run(
                [str(compiler), "daemon", "status", "--socket", str(sock_path), "--json"],
                env=d_env, capture_output=True, text=True, timeout=5, check=False,
            )
            if st.returncode == 0 and sock_path.exists():
                rpid = corpus._extract_daemon_pid(st.stdout)
                if rpid is not None and rpid == daemon_proc.pid:
                    ready = True
                    break
            time.sleep(0.05)
        if not ready:
            return (time.perf_counter_ns() - t_start) / 1_000_000.0, None, False, corpus.sha256_text("daemon_not_ready")

        peak_daemon_rss: int | None = None
        stop_sampler = threading.Event()
        rss_incomplete = False

        def _poll_daemon() -> None:
            nonlocal peak_daemon_rss
            while not stop_sampler.is_set():
                drss = _sample_process_rss_kb(daemon_proc.pid)
                if drss is not None and drss > 0:
                    peak_daemon_rss = max(peak_daemon_rss or 0, drss)
                stop_sampler.wait(0.02)

        initial_drss = _sample_process_rss_kb(daemon_proc.pid)
        if initial_drss is not None and initial_drss > 0:
            peak_daemon_rss = initial_drss
        sampler = threading.Thread(target=_poll_daemon, daemon=True)
        sampler.start()
        try:
            c_env = dict(d_env)
            c_env["KOVA_DAEMON"] = "1"
            c_env["KOVA_DAEMON_STRICT"] = "1"
            c_env["KOVA_DAEMON_ALLOW_REPLACE"] = "0"
            for f in files:
                rc, out, err, ems, crss = _run_with_process_rss([str(compiler), "check", str(f)], env=c_env, cwd=workload_dir)
                total_ms += ems
                drss_now = _sample_process_rss_kb(daemon_proc.pid)
                if drss_now is not None and drss_now > 0:
                    peak_daemon_rss = max(peak_daemon_rss or 0, drss_now)
                combined = combine_client_daemon_rss(crss, peak_daemon_rss)
                if combined is None:
                    rss_incomplete = True
                else:
                    peak_rss = max(peak_rss or 0, combined)
                ok = ok and (rc == 0)
                outputs.append(f"{f.name}:{rc}:{corpus.sha256_text(out)}:{corpus.sha256_text(err)}")

            if mutate_between:
                target = files[0]
                orig = target.read_text(encoding="utf-8")
                target.write_text(orig + "\n// holdout edit pulse\n", encoding="utf-8")
                try:
                    rc, out, err, ems, crss = _run_with_process_rss([str(compiler), "check", str(target)], env=c_env, cwd=workload_dir)
                    total_ms += ems
                    drss_now = _sample_process_rss_kb(daemon_proc.pid)
                    if drss_now is not None and drss_now > 0:
                        peak_daemon_rss = max(peak_daemon_rss or 0, drss_now)
                    combined = combine_client_daemon_rss(crss, peak_daemon_rss)
                    if combined is None:
                        rss_incomplete = True
                    else:
                        peak_rss = max(peak_rss or 0, combined)
                    ok = ok and (rc == 0)
                    outputs.append(f"edit:{rc}:{corpus.sha256_text(out)}:{corpus.sha256_text(err)}")
                finally:
                    target.write_text(orig, encoding="utf-8")
        finally:
            stop_sampler.set()
            sampler.join(timeout=2.0)
        if rss_incomplete:
            peak_rss = None

        subprocess.run(
            [str(compiler), "daemon", "stop", "--socket", str(sock_path), "--json"],
            env=d_env, capture_output=True, text=True, timeout=5, check=False,
        )
        try:
            drc = daemon_proc.wait(timeout=10.0)
            ok = ok and (drc == 0)
        except subprocess.TimeoutExpired:
            daemon_proc.kill()
            daemon_proc.wait(timeout=5.0)
            ok = False
        total_ms = max(total_ms, (time.perf_counter_ns() - t_start) / 1_000_000.0)
    finally:
        if daemon_proc is not None and daemon_proc.poll() is None:
            daemon_proc.kill()
            daemon_proc.wait(timeout=5.0)
        shutil.rmtree(sock_dir, ignore_errors=True)
    return total_ms, peak_rss, ok, corpus.sha256_text("\n".join(outputs))


def _run_holdout_once(
    compiler: Path,
    workload_id: str,
    workload_dir: Path,
    cache_dir: Path,
    work_tmp: Path,
    *,
    env_extra: Mapping[str, str],
) -> tuple[float, int | None, bool, str]:
    """Dispatch distinct workload runners for H1-H8 (SDD-06 §6.8)."""
    env = os.environ.copy()
    env.update(env_extra)
    env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KOVA_DAEMON"] = "0"
    cache_dir.mkdir(parents=True, exist_ok=True)
    work_tmp.mkdir(parents=True, exist_ok=True)

    if workload_id == "H1":
        # Self-host-like compiler build with alternate CGU count and CBPIR emit.
        env["KOVA_CGU_JOBS"] = "4"
        files = sorted(workload_dir.glob("*.kova"))
        if not files:
            raise FileNotFoundError(f"no .kova files in {workload_id}")
        obj_out = work_tmp / "h1.o"
        cbpir_out = work_tmp / "h1.cbpir"
        rc, out, err, ms, rss = _run_with_process_rss(
            [str(compiler), "build", str(files[0]), "--emit-obj", "--emit-cbpir", str(cbpir_out), "-o", str(obj_out)],
            env=env, cwd=workload_dir,
        )
        ok = (rc == 0) and obj_out.is_file() and cbpir_out.is_file()
        art_hash = _hash_files_content([cbpir_out])
        return ms, rss, ok, corpus.sha256_text(f"H1:{rc}:{art_hash}:{corpus.sha256_text(out)}:{corpus.sha256_text(err)}")

    if workload_id == "H2":
        # Cold 35-package B10 build with isolated empty cache.
        env["KOVA_NO_CACHE"] = "1"
        out_bin = work_tmp / ("h2.exe" if sys.platform == "win32" else "h2")
        rc, out, err, ms, rss = _run_with_process_rss(
            [str(compiler), "build", str(workload_dir / "src" / "main.kova"),
             "--global-cache-dir", str(cache_dir), "-o", str(out_bin)],
            env=env, cwd=workload_dir,
        )
        run_rc, run_out, run_err = 1, "", ""
        if rc == 0 and out_bin.is_file():
            run_rc, run_out, run_err, _, _ = _run_with_process_rss([str(out_bin)], env=env, cwd=work_tmp)
        ok = (rc == 0 and run_rc == 0 and out_bin.is_file())
        bin_sha = corpus.sha256_file(out_bin) if out_bin.is_file() else "MISSING"
        return ms, rss, ok, corpus.sha256_text(f"H2:{rc}:{run_rc}:{bin_sha}:{out}:{err}:{run_out}:{run_err}")

    if workload_id in ("H3", "H4"):
        # Incremental leaf edit (H3) vs root interface edit (H4).
        main_src = workload_dir / "src" / "main.kova"
        rc0, _, _, ms0, rss0 = _run_with_process_rss(
            [str(compiler), "check", str(main_src), "--global-cache-dir", str(cache_dir)],
            env=env, cwd=workload_dir,
        )
        pkg_files = sorted((workload_dir / "src").glob("*/*.kova"))
        if not pkg_files:
            raise FileNotFoundError(f"no package files in {workload_id}")
        target = pkg_files[-1] if workload_id == "H3" else pkg_files[0]
        orig = target.read_text(encoding="utf-8")
        if workload_id == "H3":
            edited = orig.replace("    return 3\n", "    return 5\n", 1)
        else:
            edited = orig.replace("    pub tag: i64,\n", "    pub tag: i64,\n    pub extra: i64,\n", 1)
        target.write_text(edited, encoding="utf-8")
        try:
            rc1, out1, err1, ms1, rss1 = _run_with_process_rss(
                [str(compiler), "check", str(main_src), "--global-cache-dir", str(cache_dir)],
                env=env, cwd=workload_dir,
            )
        finally:
            target.write_text(orig, encoding="utf-8")
        rss = max(r for r in (rss0, rss1) if r is not None) if any(r is not None for r in (rss0, rss1)) else None
        return ms0 + ms1, rss, (rc0 == 0 and rc1 == 0), corpus.sha256_text(f"{workload_id}:{rc0}:{rc1}:{out1}:{err1}")

    if workload_id == "H5":
        return _run_daemon_holdout(compiler, workload_dir, cache_dir, env_extra=env_extra, mutate_between=False)

    if workload_id == "H6":
        return _run_daemon_holdout(compiler, workload_dir, cache_dir, env_extra=env_extra, mutate_between=True)

    if workload_id == "H7":
        # Real Direct native build and execute.
        files = sorted(workload_dir.glob("*.kova"))
        if not files:
            raise FileNotFoundError(f"no .kova files in {workload_id}")
        out_bin = work_tmp / ("h7.exe" if sys.platform == "win32" else "h7")
        rc_b, out_b, err_b, ms_b, rss_b = _run_with_process_rss(
            [str(compiler), "build", "--backend=direct", str(files[0]), "-o", str(out_bin)],
            env=env, cwd=workload_dir,
        )
        rc_r = 1
        out_r = ""
        ms_r = 0.0
        if rc_b == 0 and out_bin.is_file():
            rc_r, out_r, _, ms_r, _ = _run_with_process_rss([str(out_bin)], env=env, cwd=work_tmp)
        bin_sha = corpus.sha256_file(out_bin) if out_bin.is_file() else "MISSING"
        return ms_b + ms_r, rss_b, (rc_b == 0 and rc_r == 0), corpus.sha256_text(f"H7:{rc_b}:{rc_r}:{bin_sha}:{out_b}:{err_b}:{out_r}")

    if workload_id == "H8":
        # Generics check + formal verify --emit-only --emit-smt2.
        total_ms = 0.0
        peak_rss: int | None = None
        ok = True
        parts: list[str] = []
        for src in sorted(workload_dir.glob("*.kova")):
            rc, out, err, ms, rss = _run_with_process_rss([str(compiler), "check", str(src)], env=env, cwd=workload_dir)
            total_ms += ms
            if rss is not None:
                peak_rss = max(peak_rss or 0, rss)
            ok = ok and (rc == 0)
            parts.append(f"{src.name}:{rc}:{out}:{err}")
            if "verify" in src.name:
                smt_dir = work_tmp / "smt2"
                vrc, _, _, vms, vrss = _run_with_process_rss(
                    [str(compiler), "verify", "--emit-only", "--emit-smt2", str(smt_dir), "--json", str(src)],
                    env=env, cwd=workload_dir,
                )
                total_ms += vms
                if vrss is not None:
                    peak_rss = max(peak_rss or 0, vrss)
                ok = ok and (vrc == 0)
                smt_files = sorted(smt_dir.glob("*.smt2")) if smt_dir.is_dir() else []
                parts.append(f"verify:{vrc}:{_hash_files_content(smt_files)}")
        return total_ms, peak_rss, ok, corpus.sha256_text("\n".join(parts))

    raise ValueError(f"unknown holdout workload: {workload_id}")


def promote_binary(
    decision_path: Path,
    out_dir: Path,
    *,
    forbid_overwrite: Sequence[Path] = (),
) -> Path:
    """Atomically promote candidate D with mandatory SHA-256 and symlink-safe checks."""
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if decision.get("promote") is not True or decision.get("decision") != "PROMOTE":
        reasons = decision.get("reasons", [])
        raise RuntimeError(f"promotion blocked: decision={decision.get('decision')} reasons={reasons}")
    gates = decision.get("gates")
    if not isinstance(gates, Mapping):
        raise RuntimeError("promotion blocked: decision.json missing gates dictionary")
    for gate_name in MANDATORY_PROMOTION_GATES:
        gate = gates.get(gate_name)
        if not isinstance(gate, Mapping) or gate.get("passed") is not True:
            raise RuntimeError(f"promotion blocked: mandatory gate {gate_name!r} missing or not passed")

    raw_src = decision.get("candidate_binary", "")
    if not isinstance(raw_src, str) or not raw_src.strip():
        raise RuntimeError("promotion blocked: missing candidate_binary in decision.json")
    expected_sha = str(decision.get("candidate_sha256", "")).strip().lower()
    if not corpus.is_hex64(expected_sha):
        raise RuntimeError("promotion blocked: missing or invalid candidate_sha256 in decision.json")

    src_path = Path(raw_src)
    if src_path.is_symlink():
        raise RuntimeError(f"promotion blocked: candidate binary must not be a symlink: {src_path}")
    src = Path(os.path.realpath(str(src_path)))
    if not src.is_file():
        raise FileNotFoundError(f"candidate binary missing: {src}")
    actual_src_sha = corpus.sha256_file(src)
    if actual_src_sha != expected_sha:
        raise RuntimeError(f"candidate binary SHA-256 changed since qualification: expected={expected_sha} actual={actual_src_sha}")

    if out_dir.is_symlink():
        raise RuntimeError(f"promotion blocked: destination directory must not be a symlink: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    real_out_dir = Path(os.path.realpath(str(out_dir)))

    suffix = ".exe" if sys.platform == "win32" else ""
    dest = real_out_dir / f"kova{suffix}"
    if dest.is_symlink():
        raise RuntimeError(f"promotion blocked: destination path is a symlink: {dest}")

    for forbidden in forbid_overwrite:
        f_real = Path(os.path.realpath(str(forbidden)))
        if dest == f_real:
            raise RuntimeError(f"refusing to overwrite producer/bootstrap binary: {dest}")
        if dest.exists() and f_real.exists():
            try:
                if os.path.samefile(dest, f_real):
                    raise RuntimeError(f"refusing to overwrite producer/bootstrap binary (samefile): {dest}")
            except OSError:
                pass

    with tempfile.TemporaryDirectory(prefix=".kpgo-promote-", dir=str(real_out_dir)) as staging:
        staged = Path(staging) / dest.name
        shutil.copy2(src, staged)
        staged_sha = corpus.sha256_file(staged)
        if staged_sha != expected_sha:
            raise RuntimeError(f"staged copy SHA-256 mismatch before replace: expected={expected_sha} staged={staged_sha}")
        if dest.is_symlink():
            raise RuntimeError(f"promotion blocked: destination became a symlink before replace: {dest}")
        os.replace(staged, dest)

    (real_out_dir / "promotion_receipt.json").write_text(
        json.dumps({
            "schema": 1,
            "source_decision": str(Path(os.path.realpath(str(decision_path)))),
            "promoted_binary": str(dest),
            "sha256": corpus.sha256_file(dest),
        }, indent=2) + "\n",
        encoding="utf-8",
    )
    return dest


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan-only", "--dry-run", dest="plan_only", action="store_true",
                        help="Emit qualification plan without running compilers")
    parser.add_argument("--build-root", type=Path, help="Path to self-pgo build root containing variants/{A,B,C,D}/kova")
    parser.add_argument("--llvm-profdata", type=Path, help="Path to llvm-profdata executable")
    parser.add_argument("--variants", default="A,B,C,D", help="Comma-separated variants (default: A,B,C,D)")
    parser.add_argument("--rounds", type=int, default=3, help="Measured rounds per variant (default: 3)")
    parser.add_argument("--warmups", type=int, default=3, help="Discarded warmup rounds (default: 3)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--min-speedup", type=float, default=0.05)
    parser.add_argument("--max-slowdown", type=float, default=0.03)
    parser.add_argument("--min-hot-mass", type=int, default=90)
    parser.add_argument("--require-pmu", action="store_true")
    parser.add_argument("--out-dir", type=Path, help="Output directory for summary.json and decision.json")
    parser.add_argument("--promote-from", type=Path, help="Verify decision.json and promote candidate D")
    parser.add_argument("--forbid-overwrite", action="append", default=[], type=Path)
    parser.add_argument("--json", action="store_true", help="Emit JSON output on stdout")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.rounds < 1:
        print("error: --rounds must be >= 1", file=sys.stderr)
        return 2
    if args.warmups < 0:
        print("error: --warmups must be >= 0", file=sys.stderr)
        return 2
    try:
        variants = parse_variants(args.variants)
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2

    thresholds = GateThresholds(
        min_geomean_speedup=args.min_speedup,
        max_worst_slowdown=args.max_slowdown,
        min_hot_mass_pct=args.min_hot_mass,
    )

    if args.promote_from is not None:
        if args.out_dir is None:
            print("error: --out-dir is required with --promote-from", file=sys.stderr)
            return 2
        try:
            dest = promote_binary(args.promote_from, args.out_dir, forbid_overwrite=args.forbid_overwrite)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as err:
            print(f"promotion failed: {err}", file=sys.stderr)
            return 1
        print(f"Promoted qualified compiler to {dest}")
        return 0

    if args.plan_only:
        plan = make_plan(
            variants=variants,
            rounds=args.rounds,
            warmups=args.warmups,
            seed=args.seed,
            build_root=args.build_root,
            llvm_profdata=args.llvm_profdata,
            thresholds=thresholds,
        )
        if args.out_dir is not None:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print(
                f"KPGO A/B/C/D qualification plan: variants={','.join(variants)} "
                f"rounds={args.rounds} warmups={args.warmups} seed={args.seed} "
                f"holdouts={len(corpus.HOLDOUT_WORKLOADS)} "
                f"target={plan['host']['target_triple']}"
            )
            for idx, order in enumerate(plan["rotation_schedule"]):
                print(f"  round {idx + 1}: {''.join(order)}")
            print(
                f"  promotion gates: speedup>={thresholds.min_geomean_speedup * 100:.1f}% "
                f"worst_slowdown<={thresholds.max_worst_slowdown * 100:.1f}% "
                f"hot_mass>={thresholds.min_hot_mass_pct}% "
                f"rss_geomean<={thresholds.max_rss_geomean_ratio:.2f}x "
                f"size<={thresholds.max_size_ratio:.2f}x"
            )
        return 0

    if args.build_root is None:
        print("error: --build-root is required unless --plan-only or --promote-from is set", file=sys.stderr)
        return 2
    build_root = args.build_root.resolve()
    out_dir = (args.out_dir or (build_root / "qualification")).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    exe_suffix = ".exe" if sys.platform == "win32" else ""
    variant_bins: dict[str, Path] = {}
    variant_receipts: dict[str, dict[str, Any]] = {}
    for vid in variants:
        candidate = build_root / "variants" / vid / f"kova{exe_suffix}"
        if not candidate.is_file():
            print(f"error: variant {vid} binary missing: {candidate}", file=sys.stderr)
            return 2
        variant_bins[vid] = candidate
        rec_path = build_root / "variants" / vid / "receipt.json"
        if rec_path.is_file():
            variant_receipts[vid] = json.loads(rec_path.read_text(encoding="utf-8"))

    prov_path = build_root / "merged" / "kpgo_provenance.json"
    provenance: dict[str, Any] | None = None
    profile_path: Path | None = None
    if prov_path.is_file():
        provenance = json.loads(prov_path.read_text(encoding="utf-8"))
        if provenance.get("profile_path"):
            profile_path = Path(provenance["profile_path"])

    # Fresh isolated holdout fixture directory bound directly to training provenance.
    holdout_root = Path(tempfile.mkdtemp(prefix="holdout-", dir=str(out_dir)))
    _, holdout_m, _, holdout_fx = corpus.generate_manifests(
        train_seed=corpus.DEFAULT_TRAIN_SEED, holdout_seed=args.seed
    )
    corpus._write_fixtures(holdout_root, holdout_fx)
    (holdout_root / "holdout_manifest.json").write_text(json.dumps(holdout_m, indent=2) + "\n", encoding="utf-8")

    disk_holdout_digests, disk_holdout_paths = corpus.collect_manifest_disk_digests(holdout_m, holdout_root)
    holdout_disjoint_ok = verify_training_manifest_binding(
        provenance, disk_holdout_digests, disk_holdout_paths
    )

    fp_receipt: dict[str, Any] | None = None
    fp_path = out_dir / "fixed_point_receipt.json"
    if fp_path.is_file():
        fp_receipt = json.loads(fp_path.read_text(encoding="utf-8"))
    fixed_point_verified = fp_receipt.get("fixed_point_verified") is True if fp_receipt else False

    schedule = build_schedule(variants, args.rounds, seed=args.seed)
    measurements: dict[str, dict[str, dict[str, list[Any]]]] = {
        vid: {hid: {"wall_ms": [], "rss_kb": [], "parity": [], "digests": []} for hid in REQUIRED_HOLDOUT_IDS}
        for vid in variants
    }
    raw_log = out_dir / "measurements.jsonl"
    with raw_log.open("w", encoding="utf-8") as log_fh:
        for hid in REQUIRED_HOLDOUT_IDS:
            wdir = holdout_root / "holdout" / hid
            for attempt in range(2):
                if attempt == 1:
                    rmads = [relative_mad(measurements[v][hid]["wall_ms"]) for v in variants]
                    if max(rmads) <= thresholds.max_rel_mad:
                        break
                    for v in variants:
                        measurements[v][hid] = {"wall_ms": [], "rss_kb": [], "parity": [], "digests": []}
                for vid in variants:
                    for widx in range(args.warmups):
                        _run_holdout_once(
                            variant_bins[vid], hid, wdir,
                            out_dir / "cache" / f"{vid}_{hid}_w{widx}_a{attempt}",
                            out_dir / "work" / f"{vid}_{hid}_w{widx}_a{attempt}",
                            env_extra=VARIANT_SPECS[vid]["env"],
                        )
                for round_idx, order in enumerate(schedule):
                    for vid in order:
                        wall_ms, rss_kb, ok, digest = _run_holdout_once(
                            variant_bins[vid], hid, wdir,
                            out_dir / "cache" / f"{vid}_{hid}_r{round_idx}_a{attempt}",
                            out_dir / "work" / f"{vid}_{hid}_r{round_idx}_a{attempt}",
                            env_extra=VARIANT_SPECS[vid]["env"],
                        )
                        bucket = measurements[vid][hid]
                        bucket["wall_ms"].append(wall_ms)
                        bucket["rss_kb"].append(rss_kb)
                        bucket["parity"].append(ok)
                        bucket["digests"].append(digest)
                        log_fh.write(json.dumps({
                            "attempt": attempt,
                            "round": round_idx,
                            "variant": vid,
                            "workload": hid,
                            "wall_ms": round(wall_ms, 3),
                            "rss_kb": rss_kb,
                            "parity_ok": ok,
                            "output_digest": digest,
                        }) + "\n")

    variant_summary: dict[str, dict[str, Any]] = {}
    for vid in variants:
        bin_path = variant_bins[vid]
        w_summary: dict[str, Any] = {}
        for hid in REQUIRED_HOLDOUT_IDS:
            bucket = measurements[vid][hid]
            samples = bucket["wall_ms"]
            rss_samples = bucket["rss_kb"]
            rss_complete = bool(rss_samples) and all(r is not None and r > 0 for r in rss_samples)
            w_summary[hid] = {
                "median_wall_ms": round(statistics.median(samples), 3),
                "median_rss_kb": round(statistics.median(rss_samples), 1) if rss_complete else None,
                "peak_rss_kb": max(rss_samples) if rss_complete else None,
                "rss_complete": rss_complete,
                "rel_mad": round(relative_mad(samples), 6),
                "parity_ok": all(bucket["parity"]),
                "output_digests": list(bucket["digests"]),
                "output_digest": bucket["digests"][-1] if bucket["digests"] else "",
            }
        variant_summary[vid] = {
            "binary": str(bin_path),
            "binary_sha256": corpus.sha256_file(bin_path),
            "binary_size_bytes": bin_path.stat().st_size,
            "workloads": w_summary,
        }

    decision = evaluate_promotion(
        variant_summary,
        provenance=provenance,
        profile_path=profile_path,
        variant_receipts=variant_receipts,
        fixed_point_verified=fixed_point_verified,
        fixed_point_receipt=fp_receipt,
        holdout_disjoint_verified=holdout_disjoint_ok,
        thresholds=thresholds,
        require_pmu=args.require_pmu,
        require_full_matrix=True,
        require_receipts=True,
        require_fixed_point=True,
        expected_workloads=REQUIRED_HOLDOUT_IDS,
        seed=args.seed,
    )
    summary = {
        "schema": 1,
        "build_root": str(build_root),
        "variants": variant_summary,
        "decision": decision,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "decision.json").write_text(json.dumps(decision, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(decision, indent=2))
    else:
        print(f"KPGO qualification decision: {decision['decision']}")
        for name, gate in decision["gates"].items():
            mark = "PASS" if gate["passed"] else "FAIL"
            print(f"  [{mark}] {name}: value={gate['value']} threshold={gate['threshold']}")
    return 0 if decision["promote"] else 1


if __name__ == "__main__":
    sys.exit(main())
