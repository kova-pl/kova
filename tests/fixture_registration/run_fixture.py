"""Run one stdlib demo fixture and compare its stdout with the expected file."""

import argparse
import difflib
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--fixture", required=True)
    args = parser.parse_args()

    source = args.source_dir / "tests/fixtures" / f"{args.fixture}.kova"
    expected = source.with_suffix(".stdout")
    if not source.is_file() or not expected.is_file():
        print(f"missing fixture source or expected output: {args.fixture}", file=sys.stderr)
        return 1

    try:
        with tempfile.TemporaryDirectory(
                prefix=f"fixture-registration-{args.fixture}-") as scratch:
            cache = Path(scratch) / "cache"
            cache.mkdir()
            environment = dict(
                os.environ,
                TMPDIR=scratch,
                TMP=scratch,
                TEMP=scratch,
                KEEL_CACHE_DIR=str(cache),
                KEEL_LOCAL_CACHE_DIR=str(cache),
                KEEL_GLOBAL_CACHE_DIR=str(cache / "global"),
            )
            result = subprocess.run(
                [str(args.compiler), "run", str(source)],
                cwd=args.source_dir,
                env=environment,
                capture_output=True,
            )
    except OSError as error:
        print(f"{args.fixture}: could not execute compiler {args.compiler}: {error}",
              file=sys.stderr)
        return 1

    if result.returncode != 0:
        print(f"{args.fixture}: compiler exited {result.returncode}", file=sys.stderr)
        if result.stdout:
            print("--- stdout ---", file=sys.stderr)
            print(result.stdout.decode("utf-8", errors="replace"), file=sys.stderr, end="")
        if result.stderr:
            print("--- stderr ---", file=sys.stderr)
            print(result.stderr.decode("utf-8", errors="replace"), file=sys.stderr, end="")
        return 1

    expected_bytes = expected.read_bytes()
    if result.stdout != expected_bytes:
        print(f"{args.fixture}: stdout does not match {expected.name}", file=sys.stderr)
        diff = difflib.unified_diff(
            expected_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
            result.stdout.decode("utf-8", errors="replace").splitlines(keepends=True),
            fromfile=str(expected),
            tofile=f"{args.fixture} stdout",
        )
        for line in diff:
            print(line, file=sys.stderr, end="")
        return 1

    sys.stdout.buffer.write(result.stdout)
    sys.stdout.flush()
    if result.stderr:
        print(result.stderr.decode("utf-8", errors="replace"), file=sys.stderr, end="")
    print(f"fixture registration {args.fixture}: stdout matches {expected.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
