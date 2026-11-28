"""Command-line interface for the Kovar static documentation renderer."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from ..site_model import InvalidSiteInput, SiteModelError
from .errors import SiteRenderError
from .renderer import render_site_from_mapping, write_site_files


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render a deterministic static Kovar documentation site."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="optional input JSON and output directory",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="JSON site definition (default: stdin)",
    )
    parser.add_argument(
        "-o",
        "--output",
        "--out",
        "--site",
        "--site-dir",
        "--output-dir",
        dest="output",
        type=Path,
        default=None,
        help="write the site under this directory (default: index.html on stdout)",
    )
    parser.add_argument("--site-name", help="override the site name")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail when the site model contains error diagnostics",
    )
    return parser.parse_args(argv)


def _read_input(path: Path | None) -> dict:
    if path is None or str(path) == "-":
        binary = getattr(sys.stdin, "buffer", None)
        data = (
            binary.read()
            if binary is not None
            else sys.stdin.read().encode("utf-8")
        )
        text = data.decode("utf-8")
    else:
        text = path.read_bytes().decode("utf-8")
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


def _write_stream(stream: object, text: str) -> None:
    data = text.encode("utf-8")
    binary = getattr(stream, "buffer", None)
    if binary is not None:
        binary.write(data)
        binary.flush()
        return
    stream.write(text)
    stream.flush()


def _write_stdout(text: str) -> None:
    _write_stream(sys.stdout, text)


def _write_stderr(text: str) -> None:
    _write_stream(sys.stderr, text)


def _resolve_paths(args: argparse.Namespace) -> tuple[Path | None, Path | None]:
    paths = list(args.paths)
    input_path = args.input
    output_path = args.output
    if input_path is None and paths:
        input_path = Path(paths.pop(0))
    if output_path is None and paths:
        output_path = Path(paths.pop(0))
    if paths:
        raise SiteRenderError("too many positional arguments")
    return input_path, output_path


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        input_path, output_path = _resolve_paths(args)
        document = _read_input(input_path)
        files = render_site_from_mapping(
            document,
            site_name=args.site_name,
            strict=args.strict,
        )
        if output_path is None or str(output_path) == "-":
            _write_stdout(files["index.html"])
        else:
            write_site_files(files, output_path)
    except (
        InvalidSiteInput,
        SiteModelError,
        SiteRenderError,
        OSError,
        UnicodeError,
        KeyError,
        ValueError,
    ) as error:
        _write_stderr(f"error: {error}\n")
        return 1
    return 0


__all__ = ["main", "parse_args"]
