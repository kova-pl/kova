"""Command line entry point for deterministic Kovar documentation models."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from .builder import build_site_from_mapping
from .model import InvalidSiteInput, SiteModelError
from .serialize import serialize_model, serialize_search_index, write_text


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build a deterministic multi-package Kovar documentation model."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="JSON site fixture (default: stdin)",
    )
    parser.add_argument("--model", type=Path, help="write the full site model here")
    parser.add_argument(
        "--search-index",
        type=Path,
        help="write the standalone search index here",
    )
    parser.add_argument("--site-name", help="override the fixture site name")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when the model contains error diagnostics",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="emit compact JSON instead of two-space-indented JSON",
    )
    return parser.parse_args(argv)


def _read_document(path: Path | None) -> dict[str, Any]:
    text = sys.stdin.read() if path is None else path.read_text(encoding="utf-8")
    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise InvalidSiteInput(f"invalid JSON input: {error}") from error
    if isinstance(document, list):
        document = {"packages": document}
    if not isinstance(document, dict):
        raise InvalidSiteInput(
            "site document must be a JSON object or package list"
        )
    return document


def _write_stdout(text: str) -> None:
    data = text.encode("utf-8")
    binary = getattr(sys.stdout, "buffer", None)
    if binary is None:
        sys.stdout.write(text)
        return
    binary.write(data)
    binary.flush()


def _write_or_print(path: Path | None, text: str, *, default_to_stdout: bool) -> None:
    if path is None:
        if default_to_stdout:
            _write_stdout(text)
        return
    if str(path) == "-":
        _write_stdout(text)
        return
    write_text(path, text)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        document = _read_document(args.input)
        model = build_site_from_mapping(
            document,
            site_name=args.site_name,
            strict=args.strict,
        )
    except (InvalidSiteInput, SiteModelError) as error:
        print(f"error: {error}", file=sys.stderr)
        if isinstance(error, SiteModelError):
            for item in error.diagnostics:
                print(f"  {item.code}: {item.message}", file=sys.stderr)
        return 1

    default_to_stdout = args.model is None and args.search_index is None
    _write_or_print(
        args.model,
        serialize_model(model, compact=args.compact),
        default_to_stdout=default_to_stdout,
    )
    _write_or_print(
        args.search_index,
        serialize_search_index(model.search_index, compact=args.compact),
        default_to_stdout=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
