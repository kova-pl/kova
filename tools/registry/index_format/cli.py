"""Command-line interface for validating and canonicalizing registry snapshots."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .codec import canonicalize, parse_auto
from .errors import IndexFormatError


def _read(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    return Path(path).read_bytes()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kovar-registry-index",
        description="Validate and canonicalize Kovar registry snapshots.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser(
        "validate",
        help="validate a JSON or NDJSON snapshot",
    )
    validate_parser.add_argument("path", help="snapshot path, or '-' for stdin")
    validate_parser.add_argument(
        "--quiet",
        action="store_true",
        help="produce no output on success",
    )

    canonical_parser = subparsers.add_parser(
        "canonicalize",
        help="emit the canonical snapshot representation",
    )
    canonical_parser.add_argument("path", help="snapshot path, or '-' for stdin")
    canonical_parser.add_argument(
        "--format",
        choices=("json", "ndjson"),
        default="json",
        help="output representation (default: json)",
    )
    canonical_parser.add_argument(
        "-o",
        "--output",
        help="write to this path instead of stdout",
    )

    digest_parser = subparsers.add_parser(
        "digest",
        help="print the verified snapshot digest",
    )
    digest_parser.add_argument("path", help="snapshot path, or '-' for stdin")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    try:
        payload = _read(arguments.path)
        if arguments.command == "validate":
            snapshot = parse_auto(payload)
            if not arguments.quiet:
                print(
                    f"valid {snapshot.format} epoch={snapshot.epoch} "
                    f"packages={len(snapshot.packages)} digest={snapshot.digest}"
                )
            return 0
        if arguments.command == "digest":
            print(parse_auto(payload).digest)
            return 0
        output = canonicalize(
            payload,
            ndjson=arguments.format == "ndjson",
        ).encode("utf-8")
        if arguments.output:
            Path(arguments.output).write_bytes(output)
        else:
            sys.stdout.buffer.write(output)
        return 0
    except (IndexFormatError, OSError) as error:
        code = error.code if isinstance(error, IndexFormatError) else "io_error"
        print(f"{parser.prog}: {code}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
