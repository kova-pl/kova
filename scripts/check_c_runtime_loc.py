#!/usr/bin/env python3
"""Report physical C runtime lines and optionally enforce a CI budget."""

import argparse
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-lines", type=int, metavar="N", help="fail if the combined total exceeds N"
    )
    args = parser.parse_args()
    if args.max_lines is not None and args.max_lines < 0:
        parser.error("--max-lines must be non-negative")

    root = Path(__file__).resolve().parent.parent
    groups = (
        ("C sources", "runtime/native", {".c"}),
        ("Private headers and includes", "runtime/native", {".h", ".inc"}),
        ("Public headers", "runtime/abi/include/keel/runtime", {".h"}),
    )
    total = 0
    for label, directory, suffixes in groups:
        paths = sorted(path for path in (root / directory).rglob("*")
                       if path.is_file() and path.suffix in suffixes)
        if not paths:
            parser.error(f"no {label.lower()} found in {directory}")
        subtotal = 0
        for path in paths:
            with path.open("rb") as source:
                lines = sum(1 for _ in source)
            print(f"{lines:6}  {path.relative_to(root).as_posix()}")
            subtotal += lines
        print(f"{subtotal:6}  {label} ({len(paths)} files)")
        total += subtotal

    print(f"{total:6}  Combined runtime LOC")
    if args.max_lines is not None:
        print(f"{args.max_lines:6}  Combined runtime LOC budget")
        if total > args.max_lines:
            print(f"Runtime LOC budget exceeded by {total - args.max_lines} lines")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
