"""Compare adjacent ABBA observations from a single verified execution."""

import argparse
import json
from statistics import median

from validate import read, validate, write
from benchmark_discipline import ensure_unique_profiles, paired_status


def compare(report):
    validate(report)
    left, right = ensure_unique_profiles(report["plan"]["profiles"])
    rows = []
    for case in report["cases"]:
        a, b = (case["results"][p] for p in (left, right))
        row = dict(workload=case["workload"], configuration=case["configuration"])
        rows.append(row)
        if any(side["status"] != "ok" for side in (a, b)):
            row.update(paired_status(0))
            row["reason"] = {
                p: result.get("reason", result["status"])
                for p, result in case["results"].items()
            }
            continue
        pairs = list(zip(a["raw_rounds"], b["raw_rounds"], strict=True))
        row.update(paired_status(len(pairs)))
        # "Pass" applies only to the sample count. No winner is inferred.
        if row["status"] != "Pass":
            continue
        for metric in (
            "operations_per_second",
            "peak_rss_bytes",
            "p99_ns",
            "teardown_ns",
        ):
            if metric not in pairs[0][0]["metrics"]:
                continue
            ratios = [
                y["metrics"][metric] / x["metrics"][metric]
                for x, y in pairs
                if x["metrics"][metric] > 0
            ]
            if len(ratios) == len(pairs):
                row[metric] = dict(right_over_left=ratios, median=median(ratios))
    return dict(left=left, right=right, cases=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report")
    parser.add_argument("-o", "--output")
    args = parser.parse_args()
    try:
        result = compare(read(args.report))
        if args.output:
            write(args.output, result)
        else:
            print(json.dumps(result, indent=2))
    except (ValueError, OSError, OverflowError) as exc:
        parser.error(str(exc))
