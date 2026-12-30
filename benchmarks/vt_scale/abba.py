"""Run paired VT-Next-4 ABBA benchmarks and marginal memory audits."""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

sys.dont_write_bytecode = True
from abba_report import block_order, write_report

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCHEMA = "vt-perf-abba-v1"
FEATURE_PROVIDERS = {
    "T1": "rt_sched_tpc.c",
    "E1": "rt_sched_policy.c",
    "C1": "rt_sched_sysmon.c",
    "P1": "rt_sched_policy.c",
}
PROBE_CASES = {"M1", "E1", "C1", "P1"}
SOURCES = {
    "S1": "spawn_join",
    "S2": "spawn_join",
    "W1": "work_stealing",
    "M1": "mail_contention",
    "M2": "cross_core",
    "L1": "ping_pong",
    "T1": "shard_compare",
    "E1": "edf",
    "C1": "carrier_blocking",
    "P1": "policy",
}


@dataclass(frozen=True)
class RevisionSpec:
    name: str
    label: str
    compiler: Path
    std: Path


@dataclass(frozen=True)
class WorkloadSpec:
    id: str
    case: str
    configuration: dict[str, Any]
    provider: str | None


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


def workload_spec(case: str, cfg: dict[str, Any]) -> WorkloadSpec:
    return WorkloadSpec(
        id=workload_id(case, cfg),
        case=case,
        configuration=cfg,
        provider=FEATURE_PROVIDERS.get(case),
    )


def matrix_specs(matrix: str) -> list[WorkloadSpec]:
    if matrix == "smoke":
        rows = [
            ("S1", configuration("S1", size=512, workers=4)),
            ("S2", configuration("S2", size=512, workers=4)),
            ("W1", configuration("W1", size=512, workers=1)),
            ("W1", configuration("W1", size=512, workers=2)),
            (
                "M1",
                configuration("M1", size=512, workers=1, producers=2),
            ),
            (
                "M2",
                configuration("M2", size=512, workers=4, producers=2),
            ),
            (
                "L1",
                configuration(
                    "L1",
                    size=512,
                    workers=1,
                    channel_capacity=1,
                ),
            ),
            (
                "T1",
                configuration(
                    "T1", size=512, workers=4, shards=4, mode="tpc"
                ),
            ),
            (
                "E1",
                configuration("E1", size=64, workers=1, policy="edf"),
            ),
            ("C1", configuration("C1", size=4, workers=1)),
            ("P1", configuration("P1", size=512, workers=4)),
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
                    "L1",
                    size=100000,
                    workers=1,
                    channel_capacity=1,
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
                    "L1",
                    size=100000,
                    workers=1,
                    channel_capacity=1,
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
    return [workload_spec(case, cfg) for case, cfg in rows]


def default_blocks(matrix: str) -> int:
    return 10 if matrix == "full" else 2 if matrix == "smoke" else 4


def parse_sizes(text: str) -> list[int]:
    sizes = [int(item) for item in text.split(",") if item]
    if len(sizes) < 2 or sizes != sorted(set(sizes)) or sizes[0] < 1:
        raise argparse.ArgumentTypeError(
            "expected at least two distinct increasing positive sizes"
        )
    return sizes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    for side in ("baseline", "candidate"):
        parser.add_argument(f"--{side}-compiler", type=Path, required=True)
        parser.add_argument(f"--{side}-std", type=Path, required=True)
        parser.add_argument(f"--{side}-label", required=True)
    parser.add_argument(
        "--matrix", choices=["smoke", "medium", "full"], default="smoke"
    )
    parser.add_argument("--blocks", type=int)
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--order", choices=["ABBA"], default="ABBA")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--marginal-sizes",
        type=parse_sizes,
        default=parse_sizes("10000,50000,100000"),
    )
    parser.add_argument("--marginal-samples", type=int, default=1)
    parser.add_argument("--bootstrap-resamples", type=int, default=5000)
    parser.add_argument("--bootstrap-seed", type=int, default=0xABBA)
    parser.add_argument("--timeout", type=int, default=240)
    return parser


def run_abba(args: argparse.Namespace) -> dict[str, Any]:
    block_order(args.order)
    raise NotImplementedError


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.blocks is not None and args.blocks < 1:
        parser.error("--blocks must be positive")
    if args.warmups < 0 or args.marginal_samples < 1:
        parser.error("--warmups must be non-negative and samples positive")
    if args.blocks is None:
        args.blocks = default_blocks(args.matrix)
    report = run_abba(args)
    write_report(report, args.output_dir)
    return int(report.get("status") == "failed")


if __name__ == "__main__":
    sys.exit(main())
