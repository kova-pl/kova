"""Command-line front end for the Kovar registry dependency solver."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from ..index_format import parse_auto
from ..index_format.errors import IndexFormatError
from .errors import SolverError
from .solver import solve


def _read(path: str) -> bytes:
    if path == "-":
        return sys.stdin.buffer.read()
    return Path(path).read_bytes()


def _split_assignment(value: str, option: str) -> tuple[str, str | None]:
    value = value.strip()
    for separator in ("=", "@"):
        if separator in value:
            name, remainder = value.split(separator, 1)
            name = name.strip()
            remainder = remainder.strip()
            if not name:
                raise ValueError(f"{option} requires a package name")
            return name, remainder
    return value, None


def _version_assignment(value: str, option: str) -> tuple[str, str]:
    name, version = _split_assignment(value, option)
    if version is None or not version:
        raise ValueError(f"{option} requires NAME=VERSION")
    return name, version


def _feature_assignment(value: str) -> tuple[str, tuple[str, ...]]:
    name, features = _split_assignment(value, "--features")
    if features is None:
        raise ValueError("--features requires NAME=FEATURE[,FEATURE...]")
    return name, tuple(
        feature.strip()
        for feature in features.split(",")
        if feature.strip()
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kovar-registry-solver",
        description="Resolve package requirements against a registry snapshot.",
    )
    parser.add_argument("snapshot", help="JSON or NDJSON snapshot, or '-' for stdin")
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        metavar="NAME[=REQ]",
        help="root requirement; repeat for multiple packages",
    )
    parser.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="NAME=VERSION",
        help="force an exact version",
    )
    parser.add_argument(
        "--lock",
        action="append",
        default=[],
        metavar="NAME=VERSION",
        help="prefer a locked version",
    )
    parser.add_argument(
        "--allow-yanked",
        action="append",
        default=[],
        metavar="NAME[@VERSION]|*",
        help="explicitly allow yanked package versions",
    )
    parser.add_argument(
        "--features",
        action="append",
        default=[],
        metavar="NAME=FEATURE[,FEATURE...]",
        help="request package features",
    )
    parser.add_argument(
        "--dependency-groups",
        default="normal",
        metavar="GROUP[,GROUP...]",
        help="dependency groups to traverse (default: normal)",
    )
    parser.add_argument(
        "--allow-cycles",
        action="store_true",
        help="permit dependency cycles instead of failing closed",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="output format (default: text)",
    )
    parser.add_argument("-o", "--output", help="write to this path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    arguments = parser.parse_args(argv)
    try:
        snapshot = parse_auto(_read(arguments.snapshot))
        requirements = list(arguments.require)
        pinned = [
            _version_assignment(value, "--pin")
            for value in arguments.pin
        ]
        locked = [
            _version_assignment(value, "--lock")
            for value in arguments.lock
        ]
        requested_features: dict[str, tuple[str, ...]] = {}
        for value in arguments.features:
            name, features = _feature_assignment(value)
            requested_features[name] = tuple(
                sorted(
                    set(requested_features.get(name, ()))
                    | set(features)
                )
            )
        dependency_groups = tuple(
            group.strip()
            for group in arguments.dependency_groups.split(",")
            if group.strip()
        )
        result = solve(
            snapshot,
            requirements,
            locked=locked,
            pinned=pinned,
            allow_yanked=arguments.allow_yanked,
            requested_features=requested_features,
            dependency_groups=dependency_groups,
            allow_cycles=arguments.allow_cycles,
        )
        if arguments.format == "json":
            payload = (result.to_json() + "\n").encode("utf-8")
        else:
            payload = (result.render() + "\n").encode("utf-8")
        if arguments.output:
            Path(arguments.output).write_bytes(payload)
        else:
            sys.stdout.buffer.write(payload)
        return 0
    except (IndexFormatError, SolverError, OSError, ValueError) as error:
        code = getattr(error, "code", "solver_error")
        render = getattr(error, "render", None)
        message = render() if render is not None else str(error)
        print(f"{parser.prog}: {code}: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
