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


def macos_shards(tests, jobs):
    # The build already ran the bridge ABI gate. Give the two self-links
    # exclusive access to one runner and balance everything else by COST.
    built = "kova_llvm_bridge_abi_tests"
    exclusive = ["kova_cgu_codegen_tests", "kova_llvm_zero_ll_bootstrap"]
    required = {built, *exclusive, "kova_coro_verifier_harness", "kova_coro_verifier_harness_2"}
    names = [test["name"] for test in tests]
    if len(set(names)) != len(names) or not required.issubset(names):
        raise ValueError(f"duplicate CTests or missing macOS gates: {sorted(required.difference(names))}")
    rest = [test for test in tests if test["name"] != built and test["name"] not in exclusive]
    shards = assign_shards(rest, 2, jobs)
    if any(len(set(shard) & required) != 1 for shard in shards):
        raise ValueError("macOS verifier harnesses must run on separate shards")
    return [exclusive, *shards]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", required=True)
    parser.add_argument("--shard", required=True, type=int)
    parser.add_argument("--count", required=True, type=int)
    parser.add_argument("--jobs", required=True, type=int)
    args = parser.parse_args()
    if not 1 <= args.shard <= args.count or args.jobs < 1:
        parser.error("shard must be between 1 and count, and jobs must be positive")

    ctest = ["ctest", "--preset", args.preset]
    inventory = json.loads(subprocess.check_output([*ctest, "--show-only=json-v1"], text=True))
    if args.preset == "macos-arm64-release":
        if args.count != 3:
            parser.error("macOS requires three shards")
        shards = macos_shards(inventory["tests"], args.jobs)
    else:
        shards = assign_shards(inventory["tests"], args.count, args.jobs)
    names = shards[args.shard - 1]
    if not names:
        parser.error("CTest inventory yielded an empty shard")
    pattern = "^(" + "|".join(re.escape(name) for name in names) + ")$"
    return subprocess.call([*ctest, "--parallel", str(args.jobs), "--no-tests=error", "-R", pattern])


if __name__ == "__main__":
    raise SystemExit(main())
