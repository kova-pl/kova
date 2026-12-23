#!/usr/bin/env python3
"""Check B11 wasm gzip sizes against explicit ratchet budgets."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


MIN_GZIP_BYTES = 256
MAX_GZIP_BYTES = 16 * 1024

DEFAULT_BUDGETS = {
    "kova": {"min_gzip_bytes": MIN_GZIP_BYTES, "max_gzip_bytes": MAX_GZIP_BYTES},
    "rust": {"min_gzip_bytes": MIN_GZIP_BYTES, "max_gzip_bytes": MAX_GZIP_BYTES},
}


def load_report(path: Path) -> dict:
    with path.open(encoding="utf-8") as stream:
        report = json.load(stream)
    if not isinstance(report, dict):
        raise ValueError("report must contain a JSON object")
    return report


def check_sizes(report: dict, budgets: dict = DEFAULT_BUDGETS) -> list[str]:
    """Return one diagnostic for every artifact outside its gzip budget."""
    diagnostics: list[str] = []
    rows = report.get("size_ratchet")
    if not isinstance(rows, list):
        rows = []

    seen_families: set[str] = set()
    valid_rows: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            diagnostics.append("size_ratchet contains a non-object row")
            continue
        family = row.get("family")
        if family in budgets:
            if family in seen_families:
                diagnostics.append(f"{family}: duplicate size ratchet row")
            else:
                seen_families.add(family)
                valid_rows.append(row)
        else:
            diagnostics.append(f"{family}: no size budget")

    for family in budgets:
        if family not in seen_families:
            diagnostics.append(f"{family}: missing size ratchet row")

    if diagnostics:
        return diagnostics

    for row in valid_rows:
        family = row["family"]
        gzip_bytes = row.get("gzip_bytes")
        budget = budgets.get(family)
        if not isinstance(gzip_bytes, int):
            diagnostics.append(f"{family}: gzip_bytes must be an integer")
            continue
        if gzip_bytes < budget["min_gzip_bytes"] or gzip_bytes > budget["max_gzip_bytes"]:
            diagnostics.append(
                f"{family}: gzip size {gzip_bytes} outside "
                f"[{budget['min_gzip_bytes']}, {budget['max_gzip_bytes']}]"
            )
    return diagnostics


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    diagnostics = check_sizes(load_report(args.report))
    for diagnostic in diagnostics:
        print(diagnostic)
    return 1 if diagnostics else 0


if __name__ == "__main__":
    raise SystemExit(main())
