#!/usr/bin/env python3
"""Run one cost-balanced CTest shard from a configured preset."""

import argparse
import json
import re
import subprocess


def assign_shards(tests, count, jobs):
    def weight(test):
        properties = {prop["name"]: prop["value"] for prop in test.get("properties", [])}
        duration = float(properties.get("COST", 6))
        processors = jobs if properties.get("RUN_SERIAL") else int(properties.get("PROCESSORS", 1))
        return duration * min(jobs, processors)

    entries = sorted(((weight(test), test["name"]) for test in tests),
                     key=lambda entry: (-entry[0], entry[1]))
    shards = [[] for _ in range(count)]
    loads = [0.0] * count
    for cost, name in entries:
        index = min(range(count), key=loads.__getitem__)
        shards[index].append(name)
        loads[index] += cost
    return shards


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", required=True)
    parser.add_argument("--shard", required=True, type=int)
    parser.add_argument("--count", required=True, type=int)
    parser.add_argument("--jobs", required=True, type=int)
    args = parser.parse_args()
    if not 1 <= args.shard <= args.count or args.jobs < 1:
        parser.error("shard must be between 1 and count, and jobs must be positive")

    ctest = ["ctest", "--preset", args.preset, "-LE", "release_bootstrap"]
    inventory = json.loads(subprocess.check_output([*ctest, "--show-only=json-v1"], text=True))
    names = assign_shards(inventory["tests"], args.count, args.jobs)[args.shard - 1]
    if not names:
        parser.error("CTest inventory yielded an empty shard")
    pattern = "^(" + "|".join(re.escape(name) for name in names) + ")$"
    return subprocess.call([*ctest, "--parallel", str(args.jobs), "--no-tests=error", "-R", pattern])


if __name__ == "__main__":
    raise SystemExit(main())
