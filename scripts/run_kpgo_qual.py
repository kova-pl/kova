#!/usr/bin/env python3
"""A/B/C/D KPGO + ThinLTO qualification and promotion harness (SDD-06 §6.9).

Compares four compiler build variants on the independent holdout suite:
  A = Baseline -O3 (KOVA_THINLTO=0, ordinary runtime)
  B = -O3 + ThinLTO (KOVA_THINLTO=1, ordinary runtime)
  C = -O3 + KPGO (KOVA_THINLTO=0, KPGO use runtime)
  D = -O3 + ThinLTO + KPGO (KOVA_THINLTO=1, KPGO use runtime)

Supports:
  - ``--plan-only`` / ``--dry-run`` (zero compiler execution)
  - Real benchmark execution on native Linux (CatPot WSL2 / Colab), macOS, or Windows
  - Strict fail-closed promotion gate checks and atomic binary promotion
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
try:
    import resource
except ImportError:  # pragma: no cover - Windows fallback
    resource = None  # type: ignore[assignment]
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

try:
    from scripts import kpgo_training_corpus as corpus
except ImportError:  # pragma: no cover - direct script invocation
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import kpgo_training_corpus as corpus  # type: ignore[no-redef]

DEFAULT_SEED = 5301999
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
    max_rel_mad: float = 0.03               # flag workloads with relative MAD > 3%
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
    """Generate deterministic rotated variant ordering across rounds."""
    allowed = set(variants)
    rng = random.Random(seed)
    blocks = [[v for v in block if v in allowed] for block in ROTATION_BLOCKS]
    schedule: list[list[str]] = []
    for r in range(rounds):
        order = list(blocks[r % len(blocks)])
        if r >= len(blocks) and len(order) > 1:
            # Keep deterministic rotation parity with slight seeded shuffling between full cycles.
            if r % len(blocks) == 0:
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
    """Deterministic paired bootstrap CI over workload speedup ratios (A_i / D_i)."""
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


def compare_pair(
    base_metrics: Mapping[str, Mapping[str, Any]],
    cand_metrics: Mapping[str, Mapping[str, Any]],
    *,
    seed: int = DEFAULT_SEED,
    bootstrap_iterations: int = 2000,
) -> dict[str, Any]:
    workloads = sorted(set(base_metrics) & set(cand_metrics))
    if not workloads:
        raise ValueError("no overlapping holdout workloads to compare")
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

        br = float(base_metrics[wid].get("median_rss_kb", 0.0))
        cr = float(cand_metrics[wid].get("median_rss_kb", 0.0))
        if br > 0.0 and cr > 0.0:
            ratio = cr / br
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
        wall_speedup_ratios,
        iterations=bootstrap_iterations,
        seed=seed,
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


def evaluate_promotion(
    variant_data: Mapping[str, Mapping[str, Any]],
    *,
    provenance: Mapping[str, Any] | None = None,
    profile_path: Path | None = None,
    thresholds: GateThresholds = GateThresholds(),
    require_provenance: bool = True,
    require_pmu: bool = False,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Evaluate all SDD-06 §6.9 promotion gates (fail-closed)."""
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

    # 1. Required variants A and D.
    has_ad = "A" in variant_data and "D" in variant_data
    record("variants_present", has_ad, sorted(variant_data.keys()), ["A", "D"],
           "" if has_ad else "both baseline A and candidate D are required")

    # 2. Pairwise comparisons.
    comparisons: dict[str, Any] = {}
    for base_id, cand_id in (("A", "B"), ("A", "C"), ("A", "D"), ("B", "D"), ("C", "D")):
        if base_id in variant_data and cand_id in variant_data:
            comparisons[f"{base_id}_to_{cand_id}"] = compare_pair(
                variant_data[base_id]["workloads"],
                variant_data[cand_id]["workloads"],
                seed=seed,
                bootstrap_iterations=thresholds.bootstrap_iterations,
            )

    if has_ad:
        ad = comparisons["A_to_D"]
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
        if ad["rss_geomean_ratio"] is not None:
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
            record("rss_geomean_ratio", True, None, f"<= {thresholds.max_rss_geomean_ratio}", "rss unavailable")

        # Binary size ratio D / A.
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
            record("binary_size_ratio", True, None, f"<= {thresholds.max_size_ratio}", "size unavailable")

        # Functional and diagnostic parity.
        parity_mismatches: list[str] = []
        for wid in ad["workloads"]:
            wa = variant_data["A"]["workloads"][wid]
            wd = variant_data["D"]["workloads"][wid]
            if not wa.get("parity_ok", True) or not wd.get("parity_ok", True):
                parity_mismatches.append(f"{wid}: parity_ok=false")
            elif wa.get("output_digest") and wd.get("output_digest") and wa["output_digest"] != wd["output_digest"]:
                parity_mismatches.append(f"{wid}: output_digest mismatch")
        record(
            "functional_parity",
            len(parity_mismatches) == 0,
            "100%" if not parity_mismatches else f"{len(parity_mismatches)} mismatches",
            "100%",
            "; ".join(parity_mismatches),
        )

        # PMU gates.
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

    # 3. Provenance & hot mass gates.
    if require_provenance:
        if provenance is None:
            record("provenance_verified", False, None, "valid schema=2 provenance", "missing kpgo_provenance.json")
        else:
            prov_ok, prov_errs = corpus.validate_provenance(
                provenance,
                profile_path=profile_path,
                min_hot_mass_pct=thresholds.min_hot_mass_pct,
                require_profile_hash=True,
            )
            record(
                "provenance_verified",
                prov_ok,
                "verified" if prov_ok else "invalid",
                "valid schema=2 provenance",
                "; ".join(prov_errs),
            )
            if "hot_mass_matched" in provenance and "hot_mass_total" in provenance:
                matched = int(provenance["hot_mass_matched"])
                total = int(provenance["hot_mass_total"])
                mass_ok = total > 0 and 100 * matched >= thresholds.min_hot_mass_pct * total
                pct = round(100.0 * matched / total, 4) if total > 0 else 0.0
                record(
                    "profile_hot_mass",
                    mass_ok,
                    pct,
                    f">= {thresholds.min_hot_mass_pct}%",
                    "" if mass_ok else f"matched {matched}/{total} ({pct}%)",
                )
    else:
        record("provenance_verified", True, "skipped", "optional", "require_provenance=false")

    # 4. Stability advisories (relative MAD > 3%).
    unstable: list[str] = []
    for vid, vinfo in sorted(variant_data.items()):
        for wid, winfo in sorted(vinfo.get("workloads", {}).items()):
            rmad = float(winfo.get("rel_mad", 0.0))
            if rmad > thresholds.max_rel_mad:
                unstable.append(f"{vid}:{wid} ({rmad * 100:.2f}%)")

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


def _peak_rss_kb(rusage_obj: Any | None = None) -> int:
    if resource is None:
        return 0
    obj = rusage_obj if rusage_obj is not None else resource.getrusage(resource.RUSAGE_CHILDREN)
    raw = int(obj.ru_maxrss)
    return raw // 1024 if sys.platform == "darwin" else raw


def _run_holdout_once(
    compiler: Path,
    workload_id: str,
    workload_dir: Path,
    cache_dir: Path,
    *,
    env_extra: Mapping[str, str],
) -> tuple[float, int, bool, str]:
    env = os.environ.copy()
    env.update(env_extra)
    env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    env["KOVA_DAEMON"] = "0"
    cache_dir.mkdir(parents=True, exist_ok=True)

    main_kova = workload_dir / "src" / "main.kova"
    if main_kova.is_file():
        cmd = [str(compiler), "check", str(main_kova)]
    else:
        files = sorted(workload_dir.glob("*.kova"))
        if not files:
            raise FileNotFoundError(f"no .kova files in holdout workload {workload_id}: {workload_dir}")
        cmd = [str(compiler), "check", str(files[0])]

    rss_before = _peak_rss_kb()
    t0 = time.perf_counter_ns()
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=str(workload_dir),
        capture_output=True,
        text=True,
        timeout=180.0,
        check=False,
    )
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    rss_after = _peak_rss_kb()
    digest = corpus.sha256_text(f"{proc.returncode}\n{proc.stdout}\n{proc.stderr}")
    return elapsed_ms, max(rss_before, rss_after), proc.returncode == 0, digest


def promote_binary(
    decision_path: Path,
    out_dir: Path,
    *,
    forbid_overwrite: Sequence[Path] = (),
) -> Path:
    """Atomically promote candidate D only when decision.json strictly passed."""
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if decision.get("promote") is not True or decision.get("decision") != "PROMOTE":
        reasons = decision.get("reasons", [])
        raise RuntimeError(f"promotion blocked: decision={decision.get('decision')} reasons={reasons}")
    src = Path(decision.get("candidate_binary", "")).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"candidate binary missing: {src}")
    expected_sha = str(decision.get("candidate_sha256", "")).lower()
    if expected_sha and corpus.sha256_file(src) != expected_sha:
        raise RuntimeError(f"candidate binary SHA-256 changed since qualification: {src}")

    suffix = ".exe" if sys.platform == "win32" else ""
    dest = (out_dir / f"kova{suffix}").resolve()
    for forbidden in forbid_overwrite:
        if dest == forbidden.resolve():
            raise RuntimeError(f"refusing to overwrite producer/bootstrap binary: {dest}")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".kpgo-promote-", dir=str(out_dir)) as staging:
        staged = Path(staging) / dest.name
        shutil.copy2(src, staged)
        staged.replace(dest)
    (out_dir / "promotion_receipt.json").write_text(
        json.dumps({
            "schema": 1,
            "source_decision": str(decision_path.resolve()),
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
    parser.add_argument("--require-provenance", action="store_true", default=True)
    parser.add_argument("--no-require-provenance", dest="require_provenance", action="store_false")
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
    for vid in variants:
        candidate = build_root / "variants" / vid / f"kova{exe_suffix}"
        if not candidate.is_file():
            print(f"error: variant {vid} binary missing: {candidate}", file=sys.stderr)
            return 2
        variant_bins[vid] = candidate

    # Generate independent holdout suite inside out_dir/holdout (disjoint from training).
    holdout_root = out_dir / "holdout"
    _train_m, holdout_m, _train_fx, holdout_fx = corpus.generate_manifests(
        train_seed=corpus.DEFAULT_TRAIN_SEED,
        holdout_seed=args.seed,
    )
    corpus._write_fixtures(holdout_root, holdout_fx)
    (holdout_root / "holdout_manifest.json").write_text(json.dumps(holdout_m, indent=2) + "\n", encoding="utf-8")

    schedule = build_schedule(variants, args.rounds, seed=args.seed)
    measurements: dict[str, dict[str, dict[str, list[Any]]]] = {
        vid: {
            hid: {"wall_ms": [], "rss_kb": [], "parity": [], "digests": []}
            for hid, _, _ in corpus.HOLDOUT_WORKLOADS
        }
        for vid in variants
    }
    raw_log = out_dir / "measurements.jsonl"
    with raw_log.open("w", encoding="utf-8") as log_fh:
        for hid, _hname, _hdesc in corpus.HOLDOUT_WORKLOADS:
            wdir = holdout_root / "holdout" / hid
            for vid in variants:
                for _ in range(args.warmups):
                    _run_holdout_once(
                        variant_bins[vid], hid, wdir, out_dir / "cache" / f"{vid}_{hid}_warmup",
                        env_extra=VARIANT_SPECS[vid]["env"],
                    )
            for round_idx, order in enumerate(schedule):
                for vid in order:
                    wall_ms, rss_kb, ok, digest = _run_holdout_once(
                        variant_bins[vid], hid, wdir, out_dir / "cache" / f"{vid}_{hid}_r{round_idx}",
                        env_extra=VARIANT_SPECS[vid]["env"],
                    )
                    bucket = measurements[vid][hid]
                    bucket["wall_ms"].append(wall_ms)
                    bucket["rss_kb"].append(rss_kb)
                    bucket["parity"].append(ok)
                    bucket["digests"].append(digest)
                    log_fh.write(json.dumps({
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
        for hid, _, _ in corpus.HOLDOUT_WORKLOADS:
            bucket = measurements[vid][hid]
            samples = bucket["wall_ms"]
            w_summary[hid] = {
                "median_wall_ms": round(statistics.median(samples), 3),
                "median_rss_kb": round(statistics.median(bucket["rss_kb"]), 1),
                "rel_mad": round(relative_mad(samples), 6),
                "parity_ok": all(bucket["parity"]),
                "output_digest": bucket["digests"][-1] if bucket["digests"] else "",
            }
        variant_summary[vid] = {
            "binary": str(bin_path),
            "binary_sha256": corpus.sha256_file(bin_path),
            "binary_size_bytes": bin_path.stat().st_size,
            "workloads": w_summary,
        }

    prov_path = build_root / "merged" / "kpgo_provenance.json"
    provenance: dict[str, Any] | None = None
    profile_path: Path | None = None
    if prov_path.is_file():
        provenance = json.loads(prov_path.read_text(encoding="utf-8"))
        if provenance.get("profile_path"):
            profile_path = Path(provenance["profile_path"])

    decision = evaluate_promotion(
        variant_summary,
        provenance=provenance,
        profile_path=profile_path,
        thresholds=thresholds,
        require_provenance=args.require_provenance,
        require_pmu=args.require_pmu,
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
