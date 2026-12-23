#!/usr/bin/env python3
"""Count files containing 'keel' in their path or contents, once per file."""

import argparse
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
CEILING = 1500


def matching_files():
    # Include new files before staging. Git applies ignore rules to untracked paths.
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
    )
    for raw in sorted(set(paths.split(b"\0")) - {b""}):
        relative = Path(os.fsdecode(raw))
        if relative.parts[0].startswith("build-") and len(relative.parts) > 1:
            continue
        if any(part in {".git", "build", "out", "dist", "target"}
               or part.startswith("cmake-build-")
               for part in relative.parts[:-1]):
            continue
        path = ROOT / relative
        # Never read a symlink target outside the checkout.
        if path.is_symlink():
            contents = os.fsencode(os.readlink(path))
        elif path.is_file():
            contents = path.read_bytes()
        else:
            continue  # Deleted tracked file or submodule.
        if b"keel" in raw.lower() or b"keel" in contents.lower():
            yield relative


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="list matching paths")
    parser.add_argument("--update", action="store_true",
                        help="lower the ceiling in this script to the current count")
    args = parser.parse_args()
    matches = list(matching_files())
    if args.verbose:
        for path in matches:
            print(path)
    count = len(matches)
    print(f"Zero-Keel ratchet: {count} matching files, ceiling {CEILING}")
    if count > CEILING:
        print(f"FAIL: {count - CEILING} over budget. Use --verbose to inspect paths.",
              file=sys.stderr)
        return 1
    if count < CEILING:
        if args.update:
            script = Path(__file__)
            source = script.read_text(encoding="utf-8")
            script.write_text(source.replace(f"CEILING = {CEILING}", f"CEILING = {count}", 1),
                              encoding="utf-8")
            print(f"Lowered ceiling to {count}. Commit the updated script.")
        else:
            print("Run with --update to lock in the lower count.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
