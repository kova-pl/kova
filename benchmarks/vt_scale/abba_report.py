"""Paired ABBA statistics and report generation for VT-Next-4."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ABBA_ORDER = ("A", "B", "B", "A")


def block_order(order: str = "ABBA") -> tuple[str, str, str, str]:
    if order != "ABBA":
        raise ValueError("only the strict ABBA execution order is supported")
    return ABBA_ORDER


def paired_block_ratio(
    baseline: Sequence[float],
    candidate: Sequence[float],
) -> float:
    raise NotImplementedError


def median_paired_ratio(ratios: Sequence[float]) -> float:
    raise NotImplementedError


def bootstrap_ci(
    ratios: Sequence[float],
    *,
    confidence: float = 0.95,
    resamples: int = 5000,
    seed: int = 0,
) -> dict[str, float]:
    raise NotImplementedError


def marginal_pair(
    n1: int,
    m1: float,
    n2: int,
    m2: float,
) -> dict[str, float | int]:
    raise NotImplementedError


def summarize_marginal(
    sizes: Sequence[int],
    peak_rss_bytes: Sequence[float],
) -> dict[str, Any]:
    raise NotImplementedError


def validate_report(report: dict[str, Any]) -> dict[str, Any]:
    raise NotImplementedError


def render_markdown(report: dict[str, Any]) -> str:
    raise NotImplementedError


def write_report(report: dict[str, Any], output_dir: Path) -> tuple[Path, Path]:
    raise NotImplementedError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args(argv)
    report = json.loads(args.report.read_text(encoding="utf-8"))
    validate_report(report)
    output_dir = args.output_dir or args.report.parent
    json_path, md_path = write_report(report, output_dir)
    print(f"{json_path}\n{md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
