"""Command-line interface for pinned WIT validation and fixture generation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .generator import compare_generation, generate_registry, write_generation
from .lifetimes import (
    LifetimeError,
    check_trace,
    load_handles,
    validate_handle_table,
)
from .manifest import (
    build_manifest,
    manifest_bytes,
    write_manifest,
)
from .registry import load_registry


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wit-bindgen",
        description="Pinned WASI P2 WIT world validation and deterministic bindings.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate",
        help="parse and validate every pinned WIT package",
    )
    validate.add_argument("--wit", type=Path, required=True)

    manifest = subparsers.add_parser(
        "manifest",
        help="write a canonical sha256 pin manifest for a WIT directory",
    )
    manifest.add_argument("--wit", type=Path, required=True)
    manifest.add_argument("--output", type=Path)
    manifest.add_argument(
        "--check",
        action="store_true",
        help="compare with --output instead of writing it",
    )

    generate = subparsers.add_parser(
        "generate",
        help="generate canonical Keel and C ABI fixtures",
    )
    generate.add_argument("--wit", type=Path, required=True)
    generate.add_argument("--out", type=Path, required=True)
    generate.add_argument(
        "--world",
        action="append",
        default=[],
        help="world name or canonical id; repeat to select multiple",
    )
    generate.add_argument(
        "--check",
        action="store_true",
        help="compare the output tree instead of writing it",
    )

    lifetime = subparsers.add_parser(
        "lifetime",
        help="verify resource own/borrow/drop event traces",
    )
    lifetime.add_argument("--trace", type=Path, required=True)
    lifetime.add_argument("--handles", type=Path)
    return parser


def _run_manifest(args: argparse.Namespace) -> int:
    registry = load_registry(args.wit)
    document = build_manifest(registry, args.wit)
    if args.check:
        if args.output is None:
            raise ValueError("manifest --check requires --output")
        expected = manifest_bytes(document)
        actual = args.output.read_bytes()
        if actual != expected:
            print(
                f"manifest differs: {args.output}",
                file=sys.stderr,
            )
            return 1
        print(f"manifest verified: {args.output}")
        return 0
    if args.output is None:
        sys.stdout.write(manifest_bytes(document).decode("utf-8"))
    else:
        write_manifest(args.output, document)
        print(f"manifest written: {args.output}")
    return 0


def _run_generate(args: argparse.Namespace) -> int:
    registry = load_registry(args.wit)
    files = generate_registry(
        registry,
        wit_root=args.wit,
        world_selectors=tuple(args.world),
    )
    if args.check:
        problems = compare_generation(args.out, files)
        if problems:
            for problem in problems:
                print(problem, file=sys.stderr)
            return 1
        print(f"generation verified: {args.out}")
        return 0
    write_generation(args.out, files)
    print(f"generated {len(files)} files under {args.out}")
    return 0


def _run_lifetime(args: argparse.Namespace) -> int:
    handles_document = load_handles(args.handles) if args.handles else None
    if handles_document is not None:
        problems = validate_handle_table(handles_document)
        if problems:
            print(
                json.dumps(
                    {"ok": False, "error": "invalid-handle-table", "problems": problems},
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
    try:
        summary = check_trace(
            args.trace.read_text(encoding="utf-8"),
            handles_document=handles_document,
        )
    except LifetimeError as error:
        print(json.dumps(error.as_dict(), indent=2, sort_keys=True))
        return 1
    print(json.dumps(summary.as_dict(ok=True), indent=2, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "validate":
            registry = load_registry(args.wit)
            print(
                f"validated {len(registry.interfaces)} interfaces "
                f"and {len(registry.worlds)} worlds"
            )
            return 0
        if args.command == "manifest":
            return _run_manifest(args)
        if args.command == "generate":
            return _run_generate(args)
        if args.command == "lifetime":
            return _run_lifetime(args)
        raise AssertionError(f"unhandled command {args.command}")
    except (ValueError, OSError) as error:
        print(f"wit-bindgen: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
