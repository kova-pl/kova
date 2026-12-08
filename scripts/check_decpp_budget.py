#!/usr/bin/env python3
"""Report and gate the De-C++ C++ retirement progress.

Modes:
  --report       Print per-directory .cpp/.hpp counts and line totals.
  --check-bridge Enforce the 2,500-line compiler/backend/llvm/bridge budget and reject
                 bridge references to retired source trees.
  --strict       Apply the final retirement rules across the selected root.

Only the Python standard library is used. All paths are resolved against
``--root`` (by default, the checkout containing this script), so the guard can
run from any working directory. Output is always JSON on stdout. Policy
failures exit 1; invalid roots or inputs exit 2.
"""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
from typing import Callable, Iterable, Iterator, Sequence

from check_cpp_loc_guard import is_cmake_build_tree


ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = Path("compiler/backend/llvm/bridge")
BRIDGE_LIMIT = 2500
REPORT_SUFFIXES = frozenset({".cpp", ".hpp"})
CPP_SUFFIXES = REPORT_SUFFIXES | frozenset({
    ".C", ".c++", ".cc", ".cppm", ".cxx", ".h", ".h++", ".hh", ".hxx",
    ".inc", ".inl", ".ipp", ".ixx", ".mm", ".tpp",
})

# Match the repository LOC guard: build products, generated trees, third-party
# code and benchmarks are not part of the retirement inventory. Tests are
# deliberately included because --strict requires their C++ files to be zero.
EXCLUDED_ROOT_DIRECTORIES = (
    ".cache", ".git", "benchmarks", "build", "cmake-build-*", "generated",
    "third_party", "vendor",
)

# These seven source trees are scheduled for retirement. Their C++ sources,
# headers and include fragments must be gone in --strict mode.
RETIRED_SOURCE_TREES = (
    "src/frontend", "src/sema", "src/ir", "src/comptime", "src/build",
    "src/driver", "src/obs",
)

# compiler/backend/llvm/bridge is the one retained C++ directory. The roadmap's thin
# LLVM/LLD shim is a single exact file; sibling files never inherit it.
STRICT_CPP_DIRECTORY = "compiler/backend/llvm/bridge"
STRICT_CPP_ALLOWLIST = (
    {
        "path": "src/shim/llvm_lld_shim.cpp",
        "reason": "Roadmap's single thin LLVM/LLD shim.",
    },
)
# Match check_cpp_loc_guard.py's C header exception by directory and final suffix.
C_HEADER_DIRECTORIES = ("runtime/abi/include/keel/runtime", "sdk/runtime", "runtime/native")
C_HEADER_SUFFIXES = (".h", ".inc")

# --strict treats these as primary C++ files. Other recognized C and C++
# source/header extensions are reported as adjacent variants so the final
# retirement gate cannot overlook a stray source file.
PRIMARY_CPP_SUFFIXES = REPORT_SUFFIXES | {".C"}

BRIDGE_REFERENCE = re.compile(
    r'^\s*(?:#\s*(?:include|import)|(?:export\s+)?import)\s*(?:<([^>]+)>|"([^"]+)")'
)
SOURCE_LINE_END = re.compile(r"\\[ \t\v\f]*(?:\r\n?|\n)|\r\n?|\n")
RETIRED_TREE_NAMES = frozenset(tree.rsplit("/", 1)[1] for tree in RETIRED_SOURCE_TREES)


class BudgetInputError(ValueError):
    """A required root, directory, or file is missing, unreadable, or invalid."""


def _raise_walk_error(error: OSError) -> None:
    raise BudgetInputError(f"cannot walk budget root: {error.filename or error}") from error


def _suffix(path: Path) -> str:
    return ".C" if path.suffix == ".C" else path.suffix.lower()


def _cpp_family_suffix(path: Path) -> str | None:
    """Return the last C++-family suffix, including backup-suffixed sources."""
    for suffix in reversed(path.suffixes):
        normalized = ".C" if suffix == ".C" else suffix.lower()
        if normalized in CPP_SUFFIXES:
            return normalized
    return None


def _is_cpp_family_path(path: Path) -> bool:
    if _suffix(path) in C_HEADER_SUFFIXES and any(
        _is_under(path, directory) for directory in C_HEADER_DIRECTORIES
    ):
        return False
    return _cpp_family_suffix(path) is not None


def _resolve_root(root: str | os.PathLike[str]) -> Path:
    candidate = Path(root)
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise BudgetInputError(f"budget root is not readable: {candidate}") from error
    if not resolved.is_dir():
        raise BudgetInputError(f"budget root is not a directory: {candidate}")
    return resolved


def _relative_path(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError as error:
        raise BudgetInputError(f"budget path escapes the root: {path}") from error


def _ensure_within(root: Path, path: Path, *, label: str) -> None:
    try:
        resolved = path.resolve(strict=False)
    except OSError as error:
        raise BudgetInputError(f"cannot resolve budget input: {label}") from error
    if not resolved.is_relative_to(root):
        raise BudgetInputError(f"budget input escapes the root: {label}")


def _regular_files(
    root: Path,
    directory: Path,
    *,
    suffixes: frozenset[str],
    required: bool,
) -> Iterator[Path]:
    absolute = root / directory
    if not absolute.exists():
        if required:
            raise BudgetInputError(f"required budget directory is missing: {directory.as_posix()}")
        return
    if absolute.is_symlink() or not absolute.is_dir():
        raise BudgetInputError(
            f"budget directory must be a regular directory: {directory.as_posix()}"
        )
    _ensure_within(root, absolute, label=directory.as_posix())

    for current, directories, names in os.walk(absolute, onerror=_raise_walk_error):
        current_path = Path(current)
        for name in directories:
            if (current_path / name).is_symlink():
                raise BudgetInputError(
                    f"budget directory must not be a symbolic link: "
                    f"{_relative_path(root, current_path / name)}"
                )
        directories.sort()
        for name in sorted(names):
            path = current_path / name
            if _suffix(path) not in suffixes:
                continue
            try:
                mode = path.lstat().st_mode
            except OSError as error:
                raise BudgetInputError(
                    f"cannot stat budget input: {_relative_path(root, path)}"
                ) from error
            if not stat.S_ISREG(mode):
                raise BudgetInputError(
                    f"budget input must be a regular file: {_relative_path(root, path)}"
                )
            _ensure_within(root, path, label=_relative_path(root, path))
            yield path.relative_to(root)


def _walk_inventory(root: Path, matches: Callable[[Path], bool]) -> list[Path]:
    paths: list[Path] = []
    for current, directories, names in os.walk(root, onerror=_raise_walk_error):
        current_path = Path(current)
        if current_path == root:
            directories[:] = [
                name for name in directories
                if not is_cmake_build_tree(root / name)
                and not any(fnmatchcase(name, pattern) for pattern in EXCLUDED_ROOT_DIRECTORIES)
            ]
        for name in directories:
            if (current_path / name).is_symlink():
                raise BudgetInputError(
                    f"budget directory must not be a symbolic link: "
                    f"{_relative_path(root, current_path / name)}"
                )
        directories.sort()
        for name in sorted(names):
            path = current_path / name
            relative = path.relative_to(root)
            if not matches(relative):
                continue
            try:
                mode = path.lstat().st_mode
            except OSError as error:
                raise BudgetInputError(
                    f"cannot stat budget input: {_relative_path(root, path)}"
                ) from error
            if not stat.S_ISREG(mode):
                raise BudgetInputError(
                    f"budget input must be a regular file: {_relative_path(root, path)}"
                )
            paths.append(relative)
    return sorted(paths)


def _inventory(root: Path, *, suffixes: frozenset[str]) -> list[Path]:
    return _walk_inventory(root, lambda path: _suffix(path) in suffixes)


def _backflow_inventory(root: Path) -> list[Path]:
    return _walk_inventory(root, _is_cpp_family_path)


def _read_bytes(root: Path, relative: Path) -> bytes:
    try:
        return (root / relative).read_bytes()
    except OSError as error:
        raise BudgetInputError(f"cannot read budget input: {relative.as_posix()}") from error


def _line_stats(content: bytes) -> tuple[int, int]:
    lines = content.splitlines()
    return len(lines), sum(bool(line.strip()) for line in lines)


def _summarize(root: Path, paths: Iterable[Path], *, include_files: bool) -> dict:
    entries = []
    for relative in sorted(paths):
        lines, nonempty = _line_stats(_read_bytes(root, relative))
        entries.append({
            "path": relative.as_posix(),
            "lines": lines,
            "nonempty_lines": nonempty,
        })
    summary = {
        "cpp_files": sum(_suffix(Path(entry["path"])) == ".cpp" for entry in entries),
        "hpp_files": sum(_suffix(Path(entry["path"])) == ".hpp" for entry in entries),
        "file_count": len(entries),
        "total_lines": sum(entry["lines"] for entry in entries),
        "lines": sum(entry["lines"] for entry in entries),
        "nonempty_lines": sum(entry["nonempty_lines"] for entry in entries),
    }
    if include_files:
        summary["files"] = entries
    return summary


def _directory_summary(root: Path, paths: Iterable[Path]) -> dict:
    grouped: dict[str, list[Path]] = {}
    for relative in paths:
        grouped.setdefault(relative.parent.as_posix(), []).append(relative)
    return {
        directory: _summarize(root, members, include_files=True)
        for directory, members in sorted(grouped.items())
    }


def _report(root: Path) -> dict:
    paths = _inventory(root, suffixes=REPORT_SUFFIXES)
    return {
        "summary": _summarize(root, paths, include_files=False),
        "directories": _directory_summary(root, paths),
    }


def _splice_source_lines(text: str) -> tuple[str, list[int]]:
    """Join escaped newlines and record each logical line's physical start."""
    parts = []
    line_numbers = [1]
    start = 0
    for line_number, ending in enumerate(SOURCE_LINE_END.finditer(text), start=1):
        parts.append(text[start:ending.start()])
        start = ending.end()
        if not ending[0].startswith("\\"):
            parts.append("\n")
            line_numbers.append(line_number + 1)
    parts.append(text[start:])
    return "".join(parts), line_numbers


def _code_without_comments(text: str) -> str:
    """Mask C/C++ comments while retaining newlines and string literals."""
    result = []
    index = 0
    while index < len(text):
        if text.startswith("//", index):
            newline = text.find("\n", index)
            if newline == -1:
                break
            result.append("\n")
            index = newline + 1
            continue
        if text.startswith("/*", index):
            close = text.find("*/", index + 2)
            result.append(" ")
            if close == -1:
                result.extend("\n" for _ in range(text.count("\n", index)))
                break
            result.extend("\n" for _ in range(text.count("\n", index, close)))
            index = close + 2
            continue
        if text[index] in {'"', "'"}:
            quote = text[index]
            result.append(quote)
            index += 1
            while index < len(text):
                character = text[index]
                result.append(character)
                index += 1
                if character == "\\" and index < len(text):
                    result.append(text[index])
                    index += 1
                    continue
                if character == quote:
                    break
            continue
        result.append(text[index])
        index += 1
    return "".join(result)


def _bridge_references(root: Path, paths: Iterable[Path]) -> list[dict]:
    references = []
    for relative in sorted(paths):
        text, line_numbers = _splice_source_lines(
            _read_bytes(root, relative).decode("utf-8", "replace")
        )
        for line_number, line in zip(line_numbers, _code_without_comments(text).split("\n")):
            match = BRIDGE_REFERENCE.match(line)
            if match is None:
                continue
            token = (match[1] or match[2]).replace("\\", "/").strip()
            if token:
                parts = posixpath.normpath(token).split("/")
                references.append({
                    "path": relative.as_posix(),
                    "line": line_number,
                    "token": token,
                    "forbidden": any(
                        prefix in {"src", "keel"} and tree in RETIRED_TREE_NAMES
                        for prefix, tree in zip(parts, parts[1:-1])
                    ),
                })
    return references


def check_bridge(root: str | os.PathLike[str]) -> dict:
    """Return the bridge budget and reference audit for ``root``."""
    selected = _resolve_root(root)
    paths = list(_regular_files(
        selected, BRIDGE_DIR, suffixes=CPP_SUFFIXES, required=True
    ))
    summary = _summarize(selected, paths, include_files=True)
    references = _bridge_references(selected, paths)
    violations = [reference for reference in references if reference["forbidden"]]
    if summary["total_lines"] > BRIDGE_LIMIT:
        violations.append({
            "path": BRIDGE_DIR.as_posix(),
            "line": 0,
            "token": "lines",
            "forbidden": False,
            "kind": "bridge-budget",
        })
    return {
        "directory": BRIDGE_DIR.as_posix(),
        "limit": BRIDGE_LIMIT,
        "cpp_lines": summary["total_lines"],
        "total_lines": summary["total_lines"],
        "nonempty_lines": summary["nonempty_lines"],
        "cpp_files": summary["cpp_files"],
        "hpp_files": summary["hpp_files"],
        "file_count": summary["file_count"],
        "files": summary["files"],
        "references": references,
        "violations": violations,
        "passed": summary["total_lines"] <= BRIDGE_LIMIT and not violations,
    }


def _is_under(relative: Path, directory: str) -> bool:
    parts = Path(directory).parts
    return len(relative.parts) > len(parts) and relative.parts[:len(parts)] == parts


def _strict_violation(relative: Path) -> str | None:
    cpp_family = _cpp_family_suffix(relative) in PRIMARY_CPP_SUFFIXES
    if _is_under(relative, "tests"):
        return "tests-cpp" if cpp_family else "tests-cpp-adjacent"
    if any(_is_under(relative, tree) for tree in RETIRED_SOURCE_TREES):
        return "retired-tree" if cpp_family else "retired-cpp-adjacent"
    return "unexpected-cpp" if cpp_family else "unexpected-cpp-adjacent"


def check_backflow(root: str | os.PathLike[str]) -> dict:
    """Enforce the final C++ retirement directory rules for ``root``."""
    selected = _resolve_root(root)
    violations = []
    for relative in _backflow_inventory(selected):
        if _is_under(relative, STRICT_CPP_DIRECTORY):
            continue
        if relative.as_posix() in {entry["path"] for entry in STRICT_CPP_ALLOWLIST}:
            continue
        kind = _strict_violation(relative)
        if kind is not None:
            violations.append({
                "path": relative.as_posix(),
                "line": 0,
                "token": relative.as_posix(),
                "kind": kind,
            })
    return {
        "retired_source_trees": list(RETIRED_SOURCE_TREES),
        "tests_cpp_limit": 0,
        "allowed_cpp_directory": STRICT_CPP_DIRECTORY,
        "allowlist": list(STRICT_CPP_ALLOWLIST),
        "c_header_directories": list(C_HEADER_DIRECTORIES),
        "c_header_suffixes": list(C_HEADER_SUFFIXES),
        "violations": violations,
        "passed": not violations,
    }


def build_report(
    root: str | os.PathLike[str],
    *,
    strict: bool = False,
    mode: str | None = None,
) -> dict:
    """Assemble a deterministic JSON report for ``root`` and the selected mode."""
    if mode is None:
        mode = "strict" if strict else "report"
    if mode not in {"report", "check_bridge", "strict"}:
        raise BudgetInputError(f"unknown budget mode: {mode}")

    selected = _resolve_root(root)
    inventory = _report(selected)
    report = {
        "schema": "keel-decpp-budget-v1",
        "root": selected.as_posix(),
        "mode": mode,
        "strict": mode == "strict",
        "passed": True,
        "violations": [],
        **inventory,
    }
    if mode in {"check_bridge", "strict"}:
        bridge = check_bridge(selected)
        report["bridge"] = bridge
        report["violations"].extend(bridge["violations"])
        report["passed"] = report["passed"] and bridge["passed"]
    if mode == "strict":
        backflow = check_backflow(selected)
        report["backflow"] = backflow
        report["violations"].extend(backflow["violations"])
        report["passed"] = report["passed"] and backflow["passed"]
    return report


def _error_report(root: str | os.PathLike[str], error: BudgetInputError, mode: str) -> dict:
    return {
        "schema": "keel-decpp-budget-v1",
        "root": str(root),
        "mode": mode,
        "passed": False,
        "violations": [],
        "error": {"type": "invalid_input", "message": str(error)},
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Report and gate De-C++ C++ retirement progress."
    )
    parser.add_argument(
        "--root",
        default=str(ROOT),
        help="checkout to inspect (default: the checkout containing this script)",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--report",
        dest="mode",
        action="store_const",
        const="report",
        help="inventory .cpp/.hpp files by directory (default)",
    )
    modes.add_argument(
        "--check-bridge",
        dest="mode",
        action="store_const",
        const="check_bridge",
        help="enforce the bridge budget and retired-source references",
    )
    modes.add_argument(
        "--strict",
        dest="mode",
        action="store_const",
        const="strict",
        help="enforce the final C++ retirement directory rules",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit JSON (the only supported report format)",
    )
    parser.set_defaults(mode="report")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = build_report(args.root, mode=args.mode)
    except BudgetInputError as error:
        print(json.dumps(_error_report(args.root, error, args.mode), indent=2, sort_keys=True))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
