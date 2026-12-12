#!/usr/bin/env python3
"""Report physical C/ASM runtime lines and enforce the runtime LOC budget."""

import argparse
from pathlib import Path


# KOV-1440 removed 629 runtime lines in the first phase and 1,400 in the second.
# KOV-1441 removed another 1,973 lines after counting the FS PAL and seed ABI.
DEFAULT_MAX_LINES = 36_042


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-lines", type=int, metavar="N", default=DEFAULT_MAX_LINES,
        help=f"fail if the combined total exceeds N (default: {DEFAULT_MAX_LINES})",
    )
    args = parser.parse_args()
    if args.max_lines < 0:
        parser.error("--max-lines must be non-negative")

    root = Path(__file__).resolve().parent.parent
    # Explicit production roots keep runtime tests out of the ledger. Physical
    # lines include comments and blanks; a file appears in exactly one group.
    groups = (
        ("Implementation", (("runtime/native", {".c", ".inc", ".S"}),
                            ("runtime/obs", {".inc"}),
                            ("runtime/mem", {".c", ".inc", ".S"}),
                            ("runtime/arch", {".c", ".inc", ".S"}),
                            ("bootstrap", {".c", ".inc", ".S"}))),
        ("Private headers", (("runtime/native", {".h"}),
                             ("runtime/obs", {".h"}))),
        ("Public ABI headers", (("runtime/abi/include/keel/runtime", {".h"}),)),
    )
    total = 0
    for label, roots in groups:
        paths = sorted(path for directory, suffixes in roots
                       for path in (root / directory).rglob("*")
                       if path.is_file() and path.suffix in suffixes
                       and "tests" not in path.relative_to(root).parts)
        if not paths:
            parser.error(f"no {label.lower()} found")
        subtotal = 0
        for path in paths:
            with path.open("rb") as source:
                lines = sum(1 for _ in source)
            print(f"{lines:6}  {path.relative_to(root).as_posix()}")
            subtotal += lines
        print(f"{subtotal:6}  {label} ({len(paths)} files)")
        total += subtotal

    print(f"{total:6}  Combined runtime LOC")
    print(f"{args.max_lines:6}  Combined runtime LOC budget")
    if total > args.max_lines:
        print(f"Runtime LOC budget exceeded by {total - args.max_lines} lines")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
