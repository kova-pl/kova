#!/usr/bin/env python3
"""Measure one-worker interference and matched unmanaged/managed throughput."""
import argparse
import json
from pathlib import Path
import platform
from statistics import median
import subprocess
import tempfile


def distribution(values):
    center = median(values)
    return {"median": center, "mad": median(abs(v - center) for v in values),
            "min": min(values), "max": max(values)}


def summarize(rows):
    streams = [r for r in rows if r["workload"] == "interactive"]
    totals = {key: sum(r[key] for r in streams) for key in
              ("offered", "channel_rejected", "timer_rejected", "early", "late_period")}
    latency = {key: [distribution(values) for values in zip(*(r[key] for r in streams))]
               for key in ("producer_ns", "return_ns", "external_ns", "timer_ns")}
    rates = {mode: distribution([r["batches_s"] for r in rows if r["workload"] == mode])
             for mode in ("l0", "l1")}
    overhead = 100 * (1 - rates["l1"]["median"] / rates["l0"]["median"])
    jain = [v for r in rows if r["workload"] == "l1" for v in r["jain"]]
    return dict(totals=totals, latency=latency, throughput=rates, overhead_pct=overhead,
                windows=len(jain), jain=distribution(jain))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run"], nargs="?", default="run")
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=[1], default=1)
    parser.add_argument("--rate", type=int, default=20000)
    parser.add_argument("--warmup-seconds", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=6)
    parser.add_argument("--repetitions", type=int, default=7)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("at least one repetition is required")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    report = {"host": platform.platform(), "workers": 1, "hogs": 10,
              "quantiles": ["p50", "p99", "p99.9"], "runs": rows}
    for rep in range(args.repetitions):
        # Alternate the A/B order to reduce systematic warm-cache bias.
        order = ("l1", "l0") if rep % 2 else ("l0", "l1")
        for mode in ("interactive", *order):
            cmd = [str(args.binary.resolve()), "--workload", mode, "--arrival", "fixed",
                   "--rate", str(args.rate), "--warmup-seconds", str(args.warmup_seconds),
                   "--seconds", str(args.seconds), "--json"]
            with tempfile.TemporaryFile(mode="w+") as log:
                try:
                    subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT,
                                   timeout=270, check=True)
                    log.seek(0)
                    row = json.load(log)
                    rows.append(dict(row, repetition=rep + 1))
                except (subprocess.SubprocessError, OSError, ValueError) as error:
                    log.seek(0)
                    report["failure"] = dict(command=cmd, error=str(error),
                                             tail=log.read().splitlines()[-80:])
                    args.output.write_text(json.dumps(report, indent=2) + "\n")
                    raise SystemExit(report["failure"]) from error
    report["summary"] = summarize(rows)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["summary"], indent=2))
    if report["summary"]["totals"]["early"]:
        raise SystemExit("Precise timers fired early")


if __name__ == "__main__":
    main()
