#!/usr/bin/env python3
"""Discover and run Kova ``.keel`` test suites without CTest registration."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITES = (
    "tests/conformance",
    "tests/std_compress",
    "tests/std_units",
    "tests/dev_cache",
    "tests/compiler_opt",
    "tests/rfc0018",
    "tests/workspace",
    "tests/mcp",
)
TEST_ATTRIBUTE = re.compile(r"(?m)^[ \t]*@test\b")
SINGLE_TEST_ATTRIBUTE = re.compile(r"[ \t]*@test(?:[ \t]*\(.*\)|[ \t]*)")


class DiscoveryError(ValueError):
    """A user-facing discovery or execution failure."""


def suite_root(root: Path, configured: str) -> Path:
    path = Path(configured)
    if not path.is_absolute():
        path = root / path
    if not path.is_dir():
        raise FileNotFoundError(path)
    return path.absolute()


def contains_test(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            content = stream.read()
    except OSError as error:
        raise DiscoveryError(f"cannot read {path}: {error}") from error
    return bool(TEST_ATTRIBUTE.search(content.decode("utf-8", "replace")))


def discover(
    root: Path,
    suites: list[str],
    *,
    filter_glob: str | None = None,
) -> list[Path]:
    """Return sorted pure-Kova files that declare at least one @test."""
    found: set[Path] = set()
    resolved_root = root.absolute()
    for configured in suites:
        try:
            directory = suite_root(root, configured)
        except FileNotFoundError:
            continue
        try:
            directory_prefix = directory.relative_to(resolved_root).as_posix() + "/"
        except ValueError:
            directory_prefix = directory.relative_to(root.resolve()).as_posix() + "/"
        for path in sorted(directory.rglob("*.keel")):
            if not path.is_file() or not contains_test(path):
                continue
            display = path.relative_to(root.resolve()).as_posix()
            filter_targets = (display, display.removeprefix(directory_prefix))
            if filter_glob and not any(
                fnmatch.fnmatch(value, filter_glob) or fnmatch.fnmatch(Path(value).name, filter_glob)
                for value in filter_targets
            ):
                continue
            found.add(path.absolute())
    return sorted(found, key=lambda path: path.relative_to(resolved_root).as_posix())


def resolve_compiler(root: Path, compiler: str | None) -> Path | None:
    if compiler:
        path = Path(compiler)
        if not path.is_absolute():
            path = root / path
        if not path.is_file():
            raise DiscoveryError(f"compiler does not exist: {path}")
        return path
    for candidate in (
        root / "build" / "kova",
        root / "build" / "keelc",
        root / "build" / "kova.exe",
        root / "build" / "keelc.exe",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.absolute()
    for name in ("kova", "keelc"):
        executable = shutil.which(name)
        if executable:
            return Path(executable).absolute()
    return None


def run_suite(
    root: Path,
    compiler: Path,
    suite: Path,
    timeout: float | None,
    *,
    source: Path | None = None,
) -> dict:
    started = time.monotonic()
    relative = suite.relative_to(root)
    command = [str(compiler), "test", str(source or relative)]
    env = {**os.environ, "KEELC": str(compiler)}
    if relative.as_posix() == "tests/std_units/signal/signal_test.keel":
        # The signal harness compiles and links the native process fixture.
        command = ["bash", str(suite.with_name("run_tests.sh"))]
        env["KEELC_BIN"] = str(compiler)
    try:
        result = subprocess.run(
            command,
            cwd=root,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except OSError as error:
        return {
            "suite": suite.relative_to(root).as_posix(),
            "passed": False,
            "exit_code": None,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": str(error),
        }
    except subprocess.TimeoutExpired:
        return {
            "suite": suite.relative_to(root).as_posix(),
            "passed": False,
            "exit_code": None,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": f"timed out after {timeout} seconds",
        }
    return {
        "suite": suite.relative_to(root).as_posix(),
        "passed": result.returncode == 0,
        "exit_code": result.returncode,
        "duration_seconds": round(time.monotonic() - started, 3),
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def check_suite(root: Path, suite: Path) -> dict:
    """Validate the suite without launching the compiler."""
    relative = suite.relative_to(root.resolve()).as_posix()
    try:
        content = suite.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return {
            "suite": relative,
            "passed": False,
            "exit_code": None,
            "duration_seconds": 0.0,
            "stdout": "",
            "stderr": str(error),
        }
    malformed = [
        line for line in content.splitlines()
        if line.lstrip().startswith("@test") and not SINGLE_TEST_ATTRIBUTE.fullmatch(
            line
        )
    ]
    if malformed:
        return {
            "suite": relative,
            "passed": False,
            "exit_code": None,
            "duration_seconds": 0.0,
            "stdout": "",
            "stderr": "malformed @test attribute: " + malformed[0].strip(),
        }
    return {
        "suite": relative,
        "passed": True,
        "exit_code": 0,
        "duration_seconds": 0.0,
        "stdout": "",
        "stderr": "",
    }


def run_all(
    root: Path,
    suites: list[Path],
    compiler: Path,
    *,
    parallel: int,
    timeout: float | None = None,
) -> list[dict]:
    if not suites:
        return []
    with (
        tempfile.TemporaryDirectory(prefix="kova-discovery-") as temporary,
        ThreadPoolExecutor(max_workers=min(parallel, len(suites))) as executor,
    ):
        staged = {}
        for family in ("dev_cache", "compile_baseline"):
            family_suites = [suite for suite in suites if suite.parent == root / "tests" / family]
            modules = root / "stage1" / family
            if family_suites and modules.is_dir():
                # Match the sibling-import layout of the Python harnesses.
                sources = Path(temporary) / family
                sources.mkdir()
                for module in modules.glob("*.keel"):
                    shutil.copy2(module, sources)
                for suite in family_suites:
                    staged[suite] = Path(shutil.copy2(suite, sources))
        futures = [
            executor.submit(run_suite, root, compiler, suite, timeout, source=staged.get(suite))
            for suite in suites
        ]
        results = [future.result() for future in as_completed(futures)]
    return sorted(results, key=lambda item: item["suite"])


def summarize(results: list[dict], wall_seconds: float | None = None) -> dict:
    passed = [result for result in results if result["passed"]]
    failed = [result for result in results if not result["passed"]]
    summary = {
        "schema_version": 1,
        "suites": len(results),
        "passed": len(passed),
        "failed": len(failed),
        "duration_seconds": round(sum(result["duration_seconds"] for result in results), 3),
        "failures": [
            {
                "suite": result["suite"],
                "exit_code": result["exit_code"],
                "stderr": result["stderr"],
            }
            for result in failed
        ],
    }
    if wall_seconds is not None:
        summary["wall_seconds"] = round(wall_seconds, 3)
    return summary


def render_text(summary: dict, results: list[dict]) -> str:
    lines = []
    for result in sorted(results, key=lambda item: item["suite"]):
        status = "PASS" if result["passed"] else "FAIL"
        lines.append(f"{status} {result['suite']} ({result['duration_seconds']:.3f}s)")
    lines.append(
        f"{summary['passed']} passed, {summary['failed']} failed, "
        f"{summary['suites']} total in {summary['duration_seconds']:.3f}s"
    )
    for failure in summary["failures"]:
        detail = failure["stderr"].strip()
        if detail:
            lines.extend(["", f"[FAIL] {failure['suite']}", detail])
    return "\n".join(lines) + "\n"


def command_list(args: argparse.Namespace) -> int:
    try:
        suites = discover(args.root, args.suites, filter_glob=args.filter)
        if args.json:
            print(json.dumps({
                "schema_version": 1,
                "diff": False,
                "files": [suite.relative_to(args.root.resolve()).as_posix() for suite in suites],
            }, sort_keys=True))
        else:
            for suite in suites:
                print(suite.relative_to(args.root.resolve()).as_posix())
        return 0
    except (OSError, DiscoveryError) as error:
        print(f"discover_kova_tests: {error}", file=sys.stderr)
        return 2


def command_run(args: argparse.Namespace) -> int:
    compiler = None if args.check else resolve_compiler(args.root, args.compiler)
    if compiler is None and not args.check:
        print("discover_kova_tests: no kova/keelc found; pass --compiler", file=sys.stderr)
        return 2
    started = time.monotonic()
    try:
        suites = discover(args.root, args.suites, filter_glob=args.filter)
        if not suites:
            print("discover_kova_tests: no pure-Kova test suites matched", file=sys.stderr)
            return 2
        if args.check:
            results = [check_suite(args.root, suite) for suite in suites]
        else:
            results = run_all(
                args.root, suites, compiler,
                parallel=args.parallel,
                timeout=args.timeout,
            )
        summary = summarize(results, time.monotonic() - started)
        if args.json:
            document = {"summary": summary, "results": results}
            print(json.dumps(document, sort_keys=True))
        else:
            print(render_text(summary, results), end="")
        return 0 if summary["failed"] == 0 else 1
    except (OSError, DiscoveryError) as error:
        print(f"discover_kova_tests: {error}", file=sys.stderr)
        return 2


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="repository root",
    )
    parser.add_argument(
        "--suite", dest="suites", action="append",
        help="test suite directory; may be repeated to override the default roots",
    )
    parser.add_argument("--list", action="store_true", help="list discovered suites")
    parser.add_argument("--compiler", help="kova/keelc executable")
    parser.add_argument("--parallel", type=positive_int, default=max(1, os.cpu_count() or 1))
    parser.add_argument("--filter", help="fnmatch glob against repository-relative paths")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--timeout", type=positive_float, help="per-suite timeout in seconds")
    parser.add_argument("--check", action="store_true",
                        help="validate suites without invoking a compiler")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.root = args.root.resolve()
    args.suites = args.suites or list(DEFAULT_SUITES)
    if args.list:
        return command_list(args)
    return command_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
