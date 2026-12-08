#!/usr/bin/env python3
"""Classify changed repository paths for the cold-seed CI gate."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


HIGH_RISK_FILES = frozenset({
    "compiler/target_abi.keel",
    "scripts/ci_cache_helper.py",
    "scripts/check_rt_abi_parity.py",
    "CMakeLists.txt",
    "CMakePresets.json",
})
HIGH_RISK_DIRECTORIES = ("bootstrap/", "cmake/")


class MissingBase(ValueError):
    """The event has no locally available base commit."""


def match_paths(paths):
    return sorted({
        path for path in paths
        if path in HIGH_RISK_FILES or path.startswith(HIGH_RISK_DIRECTORIES)
    })


def git_paths(base, head):
    if not base or not base.strip("0"):
        raise MissingBase("the diff base is empty or all zeros")

    base_commit = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"],
        capture_output=True,
    )
    if base_commit.returncode == 1:
        raise MissingBase(f"the diff base {base!r} is unavailable")
    base_commit.check_returncode()

    head_commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}"],
        stderr=subprocess.PIPE,
    )
    # Treat renames as deletions and additions so both paths are classified.
    changed = subprocess.check_output(
        ["git", "diff", "--no-ext-diff", "--no-relative", "--no-renames", "--name-only", "-z",
         base_commit.stdout.decode("ascii").strip(), head_commit.decode("ascii").strip(), "--"],
        stderr=subprocess.PIPE,
    )
    return os.fsdecode(changed).split("\0")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--paths-file", type=Path, help="read one repository path per line")
    source.add_argument("--git-diff", metavar="BASE..HEAD", help="compare two Git commits")
    parser.add_argument("paths", nargs="*", help="changed repository paths")
    parser.add_argument("--fallback-escalate", action="store_true",
                        help="require cold-seed if the Git diff is unavailable")
    parser.add_argument("--github-output", type=Path, help="append GitHub Actions outputs")
    parser.add_argument("--json", action="store_true", help="print the decision as JSON")
    args = parser.parse_args(argv)
    if args.paths and (args.paths_file is not None or args.git_diff is not None):
        parser.error("choose exactly one path source")

    reason = None
    if args.git_diff is not None:
        base, separator, head = args.git_diff.partition("..")
        if not separator:
            parser.error("--git-diff requires BASE..HEAD")
        try:
            paths = git_paths(base, head)
        except MissingBase as exc:
            paths, reason = [], str(exc)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = (os.fsdecode(exc.stderr).strip()
                      if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc))
            reason = f"could not compare Git commits: {detail}"
            if not args.fallback_escalate:
                parser.exit(1, f"{reason}\n")
            paths = []
    elif args.paths_file is not None:
        paths = args.paths_file.read_text(encoding="utf-8", errors="surrogateescape").split("\n")
    else:
        paths = args.paths

    matched = match_paths(paths)
    cold_seed = bool(matched) or (reason is not None and args.fallback_escalate)
    outputs = f"cold_seed={str(cold_seed).lower()}\nmatched_paths={json.dumps(matched)}\n"
    if reason is not None:
        print(f"CI escalation fallback (cold_seed={str(cold_seed).lower()}): {reason}", file=sys.stderr)
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(outputs)
    if args.json:
        print(json.dumps({"cold_seed": cold_seed, "matched_paths": matched, "reason": reason}))
    else:
        print(outputs, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
