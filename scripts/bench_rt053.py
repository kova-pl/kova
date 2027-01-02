#!/usr/bin/env python3
"""Open-loop RT053 measurements and scoped RFC 053 sections 23–24 gates."""
import argparse
import json
from pathlib import Path
import platform
from statistics import median
import subprocess
import tempfile

CPU = ("l0", "l1", "groups_1_2_4", "mixed_431")
CERTIFIED_WORKERS = (1, 2, 4, 8)
METRICS = ("producer_ns", "external_ns", "channel_internal_ns", "settlement_resume_ns",
           "firing_ns", "timer_internal_ns", "timer_resume_ns", "timer_external_ns")
PIN = "57ce2fa88"


def distribution(values):
    center = median(values)
    return dict(median=center, mad=median(abs(v - center) for v in values),
                min=min(values), max=max(values))


def fairness(row):
    weights = row["weights"]
    windows = row["cpu_ns"]
    if len(windows) != row["seconds"] or any(len(w) != len(weights) for w in windows):
        raise ValueError("incomplete CPU windows")
    jain = []
    for window in windows:
        normalized = [cpu / weight for cpu, weight in zip(window, weights)]
        denominator = len(weights) * sum(x*x for x in normalized)
        jain.append(sum(normalized)**2 / denominator if denominator else 0)
    totals = list(map(sum, zip(*windows)))
    shares = [t / sum(totals) if sum(totals) else 0 for t in totals]
    errors = [abs(share * sum(weights) / weight - 1) for share, weight in zip(shares, weights)]
    return dict(weighted_jain=jain, cpu_shares=shares, max_relative_error=max(errors))


def summarize(rows):
    summary = {}
    for workload in sorted({r["workload"] for r in rows}):
        group = [r for r in rows if r["workload"] == workload]
        if "batches_s" in group[0]:
            item = {"batches_s": distribution([r["batches_s"] for r in group])}
            if "cpu_ns" in group[0]:
                item["weighted_jain"] = distribution([j for r in group for j in r["weighted_jain"]])
                item["worst_share_error"] = max(r["max_relative_error"] for r in group)
            summary[workload] = item
            continue
        for load in sorted({r["load_pct"] for r in group}):
            runs = [r for r in group if r["load_pct"] == load]
            item = {k: sum(r[k] for r in runs) for k in (
                "offered", "late_period", "channel_rejected", "channel_samples",
                "timer_samples", "early", "clock_errors", "dropped", "fallback", "idle_hog_windows")}
            for key in METRICS:
                samples = [r[key] for r in runs if r[key] is not None]
                if samples:
                    item[key] = [distribution(q) for q in zip(*samples)]
            summary[f"{workload}@{load}"] = item
    if "l1" in summary and "l0" in summary:
        summary["managed_overhead_pct"] = 100 * (1 - summary["l1"]["batches_s"]["median"] /
                                                   summary["l0"]["batches_s"]["median"])
    return summary


def gates(rows, calibration, workloads):
    """Evaluate each measured source separately. A missing measurement fails closed."""
    checks = {}

    def check(name, actual, requirement, passed):
        checks[name] = dict(actual=actual, requirement=requirement, passed=bool(passed))

    check("warmup_s", min(r["warmup"] for r in rows), ">=10", all(r["warmup"] >= 10 for r in rows))
    check("measurement_s", min(r["seconds"] for r in rows), ">=60", all(r["seconds"] >= 60 for r in rows))
    for mode in (*CPU, "pinned", "candidate", *workloads):
        group = [r for r in rows if r["workload"] == mode]
        if mode in workloads:
            group = [r for r in group if r["load_pct"] == 70]
        repeats = len({r["repetition"] for r in group})
        check(mode + ".repetitions", repeats, ">=7", repeats >= 7)
        if mode in ("groups_1_2_4", "mixed_431"):
            duration = min((len(r["cpu_ns"]) for r in group), default=0)
            check(mode + ".continuous_s", duration, ">=30", duration >= 30)
            error = max((r["max_relative_error"] for r in group), default=None)
            check(mode + ".worst_share_error", error, "<=0.05", error is not None and error <= 0.05 + 1e-12)
        if mode not in workloads:
            continue
        bracket = calibration.get(mode, {})
        rate, high = bracket.get("capacity"), bracket.get("overloaded")
        trials = bracket.get("trials", [])
        valid = (rate and high and rate < high <= rate * 1.25 and group
                 and all(r["rate"] == rate * 70 // 100 for r in group)
                 and any(t["rate"] == rate and t["completed_in_window"] >= .99 * t["offered"]
                         for t in trials)
                 and any(t["rate"] == high and t["completed_in_window"] < .99 * t["offered"]
                         for t in trials))
        check(mode + ".calibrated", rate, "70% of bracketed capacity", valid)
        timer = mode.startswith("timer")
        samples = "timer_samples" if timer else "channel_samples"
        count = min((r[samples] for r in group), default=0)
        check(mode + ".resumed_samples", count, ">=100000 per run", count >= 100000)
        if timer:
            precise = all(r["precise"] and not r["fallback"] for r in group)
            check(mode + ".precise", precise, "nanosecond PAL, no fallback", group and precise)
            missing = sum(r["offered"] - r["channel_rejected"] - r[samples] for r in group)
            check(mode + ".missing_returns", missing, "0", group and missing == 0)

        def tail(key, index, threshold, strict=False):
            values = [r[key][index] for r in group if r[key]]
            worst = max(values, default=None)
            label = "primary_p99.9" if strict else "p99" if index == 1 else "p99.9"
            ok = worst is not None and len(values) == len(group)
            check(f"{mode}.{key}.{label}", worst, ("<" if strict else "<=") + str(threshold),
                  ok and (worst < threshold if strict else worst <= threshold))

        internal = "timer_internal_ns" if timer else "channel_internal_ns"
        tail(internal, 1, 150000)
        tail(internal, 2, 500000)
        tail(internal, 2, 1000000, True)
        if timer:
            tail("firing_ns", 1, 150000)
            tail("firing_ns", 2, 500000)
            tail("timer_resume_ns", 1, 150000)
            tail("timer_resume_ns", 2, 500000)
            tail("timer_resume_ns", 2, 1000000, True)
    for name in ("early", "clock_errors", "dropped", "idle_hog_windows"):
        errors = sum(r.get(name, 0) for r in rows)
        check(name, errors, "0", errors == 0)
    base = [r for r in rows if r["workload"] == "pinned"]
    candidate = [r for r in rows if r["workload"] == "candidate"]
    ratio = None
    if (base and candidate and all(r["revision"].startswith(PIN) for r in base)
            and all(not r["revision"].startswith(PIN) for r in candidate)):
        ratio = median(r["batches_s"] for r in candidate) / median(r["batches_s"] for r in base)
    check("historical_l0_ratio", ratio, ">=0.97 vs " + PIN, ratio is not None and ratio >= .97)
    return checks


def execute(cmd, report):
    with tempfile.TemporaryFile(mode="w+") as log:
        try:
            subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, timeout=270, check=True)
            log.seek(0)
            return json.load(log)
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            log.seek(0)
            report["failure"] = dict(command=cmd, error=str(error), tail=log.read().splitlines()[-80:])
            raise SystemExit(report["failure"]) from error


def probe(args, report, workers, mode, rate, calibrating=False):
    seconds = args.probe_seconds if calibrating else args.seconds
    warmup = 0 if calibrating else args.warmup_seconds
    timer = mode.startswith("timer_")
    cmd = [str(args.binary.resolve()), "--workers", str(workers), "--arrival", "fixed",
           "--workload", "timer" if timer else mode, "--rate", str(rate),
           "--warmup-seconds", str(warmup), "--seconds", str(seconds), "--json"]
    if timer:
        cmd.extend(["--timer-us", mode.split("_")[1]])
    row = execute(cmd, report)
    row["workload"] = mode
    if mode in CPU:
        row.update(fairness(row))
    return row


def calibrate(args, report, workers, mode, result):
    # Find a sustainable point and an overloaded point with the same hogs,
    # queue capacity and timer duration as the measured workload. Count only
    # completions inside the window. Draining late cannot increase capacity.
    trials = result["trials"] = []
    low, high, rate = 0, None, args.rate
    maximum = min(1000000, 10000000 // (args.seconds + args.warmup_seconds))
    for _ in range(14):
        trial = probe(args, report, workers, mode, rate, True)
        trials.append(trial)
        if trial["completed_in_window"] >= .99 * trial["offered"]:
            low = rate
        else:
            high = rate
        if high and low and high <= low * 1.25:
            break
        next_rate = (low + high) // 2 if high else min(maximum, 2 * rate)
        if not next_rate or next_rate == rate:
            break
        rate = next_rate
    result.update(capacity=low if low and high and high <= low * 1.25 else None,
                  sustainable=low, overloaded=high)


def run(args, report, workers, section, modes):
    cal = section["calibration"]
    rows = section["runs"]
    if args.calibration:
        saved = json.loads(args.calibration.read_text())
        cal.update(saved["workers"][str(workers)]["calibration"])
        for mode in modes:
            if mode not in cal or any(t["workers"] != workers or t["workload"] != mode
                                      for t in cal[mode]["trials"]):
                raise ValueError(f"incompatible calibration for {workers}/{mode}")
    elif not args.fixed_rate:
        for mode in modes:
            cal[mode] = {}
            calibrate(args, report, workers, mode, cal[mode])
    if args.action == "calibrate":
        return
    for rep in range(1, args.repetitions + 1):
        for mode in modes:
            capacity = cal.get(mode, {}).get("capacity")
            for load in args.loads if capacity else [0]:
                rate = int(capacity * load / 100) if capacity else args.rate
                row = probe(args, report, workers, mode, rate)
                rows.append(dict(row, repetition=rep, load_pct=load))
        for mode in CPU if rep % 2 else reversed(CPU):
            rows.append(dict(probe(args, report, workers, mode, 1), repetition=rep))
        if args.pinned_l0:
            pair = [("pinned", args.pinned_l0), ("candidate", args.candidate_l0)]
            for mode, binary in pair if rep % 2 else reversed(pair):
                row = execute([str(binary.resolve()), str(workers), str(args.warmup_seconds),
                               str(args.seconds)], report)
                rows.append(dict(row, workload=mode, repetition=rep))
    section["summary"] = summarize(rows)
    section["gates"] = gates(rows, cal, modes)


def numbers(s):
    return list(dict.fromkeys(int(v) for v in s.split(",")))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "calibrate"], nargs="?", default="run")
    p.add_argument("--binary", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--workers", type=numbers,
                   help="comma-separated counts (default: 1, or all required counts with --certify)")
    p.add_argument("--rate", type=int, default=20000, help="initial calibration or fixed rate")
    p.add_argument("--loads", type=numbers, default=[70])
    p.add_argument("--timer-us", type=numbers, default=[250])
    p.add_argument("--warmup-seconds", type=int, default=1)
    p.add_argument("--seconds", type=int, default=6)
    p.add_argument("--probe-seconds", type=int, default=2)
    p.add_argument("--repetitions", type=int, default=7)
    p.add_argument("--calibration", type=Path)
    p.add_argument("--fixed-rate", action="store_true")
    p.add_argument("--pinned-l0", type=Path)
    p.add_argument("--candidate-l0", type=Path)
    p.add_argument("--certify", action="store_true", help="fail on any scoped gate or missing evidence")
    args = p.parse_args()
    if args.workers is None:
        args.workers = list(CERTIFIED_WORKERS) if args.certify else [1]
    if (args.repetitions < 1 or not 1 <= args.seconds <= 120 or not 0 <= args.warmup_seconds <= 120
            or not 1 <= args.probe_seconds <= 120 or not 1 <= args.rate <= 1000000
            or not all(1 <= w <= 256 for w in args.workers)
            or not all(1 <= t <= 100000 for t in args.timer_us)
            or not all(1 <= load <= 200 for load in args.loads)
            or bool(args.pinned_l0) != bool(args.candidate_l0)
            or (args.fixed_rate and args.calibration)
            or (args.action == "calibrate" and (args.fixed_rate or args.calibration or args.certify))):
        p.error("invalid measurement parameters or incomplete L0 pair")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = dict(host=platform.platform(), scope="MPMC, precise timers, CPU shares and L0 throughput",
                  quantiles=["p50", "p99", "p99.9"], workers={})
    modes = ["interactive", *(f"timer_{us}" for us in args.timer_us)]
    failed = []
    if args.certify:
        missing = [str(w) for w in CERTIFIED_WORKERS if w not in args.workers]
        if missing:
            failed.append("missing required worker counts: " + ", ".join(missing))
    try:
        for workers in args.workers:
            section = report["workers"][str(workers)] = dict(calibration={}, runs=[])
            run(args, report, workers, section, modes)
            for key, gate in section.get("gates", {}).items():
                if not gate["passed"]:
                    failed.append(f"{workers}/{key}")
        if args.action == "run":
            report["failed_gates"] = failed
            report["scoped_gates_certified"] = args.certify and not failed
    finally:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    if args.certify and failed:
        raise SystemExit("Failed gates: " + ", ".join(failed))
    if any(k.endswith("/early") for k in failed):
        raise SystemExit("Early timer delivery")


if __name__ == "__main__":
    main()
