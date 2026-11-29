#!/usr/bin/env python3
"""Run every dedicated Keel benchmark suite sequentially in canonical order."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Sequence


BENCHMARKS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Suite:
    """A benchmark folder and the Python entry point it owns."""

    name: str
    directory: str
    runner: str
    accepts_keelc: bool
    supports_smoke: bool


SUITES: tuple[Suite, ...] = (
    Suite("cross_lang", "cross_lang", "run_all.py", accepts_keelc=False, supports_smoke=False),
    Suite("b7_json_string_cow", "b7_json_string_cow", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b8_c10k_io", "b8_c10k_io", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b9_ui_ssr_web", "b9_ui_ssr_web", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b10_monorepo_incremental", "b10_monorepo_incremental", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b11_wasm_runtime", "b11_wasm_runtime", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b12_err_obs_overhead", "b12_err_obs_overhead", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b13_compiler_lsp", "b13_compiler_lsp", "run.py", accepts_keelc=True, supports_smoke=True),
    Suite("b14_agent_aci_ablation", "b14_agent_aci_ablation", "run.py", accepts_keelc=True, supports_smoke=True),
)

SUITE_NAMES = tuple(suite.name for suite in SUITES)
SUITE_BY_NAME = {suite.name: suite for suite in SUITES}
JSON_HASH_PATTERN = re.compile(r"Report JSON SHA-256[^\n]*?([0-9a-fA-F]{64})")


class ReportIntegrityError(RuntimeError):
    """Raised when the paired benchmark reports are missing or inconsistent."""


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def parse_suite_tokens(raw: str) -> tuple[str, ...]:
    tokens = tuple(token.strip() for token in raw.split(",") if token.strip())
    if not tokens:
        raise ValueError("--suites must contain at least one suite name")
    unknown = sorted(set(tokens) - set(SUITE_NAMES) - {"all"})
    if unknown:
        raise ValueError(
            f"unknown suite(s): {', '.join(unknown)}; expected one of "
            f"{', '.join(SUITE_NAMES)}, or all"
        )
    return tokens


def select_suites(raw: str, *, smoke: bool, verify_sync: bool) -> tuple[list[Suite], bool]:
    tokens = parse_suite_tokens(raw)
    if "all" in tokens:
        selected = list(SUITES)
    else:
        selected = [suite for suite in SUITES if suite.name in tokens]

    skip_cross_lang = smoke and not verify_sync and "cross_lang" not in tokens
    if skip_cross_lang:
        selected = [suite for suite in selected if suite.name != "cross_lang"]
    return selected, skip_cross_lang


def suite_paths(suite: Suite, benchmarks_dir: Path) -> tuple[Path, Path]:
    directory = benchmarks_dir / suite.directory
    return directory, directory / suite.runner


def print_suite_list(benchmarks_dir: Path) -> None:
    rows = []
    for suite in SUITES:
        directory, runner = suite_paths(suite, benchmarks_dir)
        rows.append(
            (
                suite.name,
                f"{suite.directory}/",
                suite.runner,
                "yes" if directory.is_dir() else "no",
                "yes" if runner.is_file() else "no",
            )
        )

    headers = ("SUITE", "DIRECTORY", "RUNNER", "FOLDER_EXISTS", "RUNNER_EXISTS")
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rows))
        for index in range(len(headers))
    ]
    print("  ".join(value.ljust(widths[index]) for index, value in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)))


def preflight(
    suites: Sequence[Suite], benchmarks_dir: Path, allow_missing: bool
) -> tuple[list[Suite], list[str]]:
    runnable: list[Suite] = []
    missing: list[str] = []
    for suite in suites:
        directory, runner = suite_paths(suite, benchmarks_dir)
        if not directory.is_dir():
            missing.append(f"suite {suite.name!r}: folder does not exist: {directory}")
        elif not runner.is_file():
            missing.append(f"suite {suite.name!r}: runner does not exist: {runner}")
        else:
            runnable.append(suite)

    if missing:
        if not allow_missing:
            return runnable, missing
        for message in missing:
            print(f"warning: skipping {message}", file=sys.stderr)
    return runnable, []


def suite_command(suite: Suite, runner: Path, args: argparse.Namespace) -> list[str]:
    command = [sys.executable, str(runner)]
    if args.verify_sync:
        command.append("--verify-sync")
        return command

    if args.keelc is not None and suite.accepts_keelc:
        command.extend(("--keelc", str(Path(args.keelc).expanduser().resolve())))
    command.extend(("--rounds", str(args.rounds)))
    if args.smoke and suite.supports_smoke:
        command.append("--smoke")
    return command


def verify_report_pair(directory: Path) -> tuple[str, str]:
    json_path = directory / "results.json"
    markdown_path = directory / "results.md"
    if not json_path.is_file():
        raise ReportIntegrityError(f"missing {json_path}")
    if not markdown_path.is_file():
        raise ReportIntegrityError(f"missing {markdown_path}")

    json_data = json_path.read_bytes()
    try:
        report = json.loads(json_data)
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ReportIntegrityError(f"invalid JSON report {json_path}: {err}") from err
    if not isinstance(report, dict):
        raise ReportIntegrityError(f"JSON report is not an object: {json_path}")

    markdown_data = markdown_path.read_bytes()
    try:
        markdown = markdown_data.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ReportIntegrityError(f"invalid UTF-8 Markdown report {markdown_path}: {err}") from err

    embedded_hashes = JSON_HASH_PATTERN.findall(markdown)
    if not embedded_hashes:
        raise ReportIntegrityError(
            f"{markdown_path} does not contain a Report JSON SHA-256 value"
        )

    json_sha256 = hashlib.sha256(json_data).hexdigest()
    if any(value.lower() != json_sha256 for value in embedded_hashes):
        raise ReportIntegrityError(
            f"{markdown_path} references a different results.json SHA-256"
        )
    markdown_sha256 = hashlib.sha256(markdown_data).hexdigest()
    return json_sha256, markdown_sha256


def run_suites(suites: Sequence[Suite], args: argparse.Namespace, benchmarks_dir: Path) -> int:
    failures: list[str] = []
    started = time.perf_counter()
    total = len(suites)

    for index, suite in enumerate(suites, start=1):
        directory, runner = suite_paths(suite, benchmarks_dir)
        command = suite_command(suite, runner, args)
        print(f"[{index}/{total}] {suite.name}", flush=True)
        print(f"      command: {shlex.join(command)}", flush=True)
        if args.smoke and not args.verify_sync and not suite.supports_smoke:
            print(
                f"      warning: {suite.name} does not support --smoke; running it normally",
                file=sys.stderr,
                flush=True,
            )

        suite_started = time.perf_counter()
        try:
            completed = subprocess.run(
                command,
                cwd=benchmarks_dir.parent,
                check=False,
            )
            exit_code = completed.returncode
        except OSError as err:
            print(f"      failed to start: {err}", file=sys.stderr, flush=True)
            exit_code = 1
        elapsed = time.perf_counter() - suite_started

        if exit_code == 0 and args.verify_sync:
            try:
                json_sha256, markdown_sha256 = verify_report_pair(directory)
            except ReportIntegrityError as err:
                print(f"      report integrity: FAIL ({err})", flush=True)
                exit_code = 1
            else:
                print(
                    "      report integrity: PASS "
                    f"(results.json sha256 {json_sha256}; results.md sha256 {markdown_sha256})",
                    flush=True,
                )

        status = "PASS" if exit_code == 0 else "FAIL"
        print(f"      status: {status} (exit {exit_code}, {elapsed:.3f}s)", flush=True)
        if exit_code != 0:
            failures.append(suite.name)

    total_elapsed = time.perf_counter() - started
    passed = total - len(failures)
    print(f"summary: {passed}/{total} suites passed in {total_elapsed:.3f}s")
    if failures:
        print(f"failed suites: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--suites",
        metavar="LIST|all",
        default=None,
        help="comma-separated suite names, or all (default: all)",
    )
    parser.add_argument(
        "--keelc",
        metavar="PATH",
        help="compiler path forwarded to suites that accept --keelc",
    )
    parser.add_argument(
        "--rounds",
        type=positive_int,
        default=3,
        metavar="N",
        help="measured rounds per profile (default: 3)",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="forward --smoke to B7-B14; skip cross_lang unless explicitly selected",
    )
    parser.add_argument(
        "--verify-sync",
        action="store_true",
        help="verify each suite's results.json/results.md pair without measuring",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="warn and skip selected suites whose folders or runners are absent",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="list registered suites and whether their folders and runners exist",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, benchmarks_dir: Path | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(benchmarks_dir).resolve() if benchmarks_dir is not None else BENCHMARKS_DIR

    if args.list:
        print_suite_list(root)
        return 0

    requested = args.suites if args.suites is not None else "all"
    try:
        selected, skip_cross_lang = select_suites(
            requested,
            smoke=args.smoke,
            verify_sync=args.verify_sync,
        )
    except ValueError as err:
        parser.error(str(err))

    if skip_cross_lang:
        print(
            "warning: --smoke skips cross_lang; select it explicitly with "
            "--suites cross_lang to run it",
            file=sys.stderr,
        )

    runnable, missing = preflight(selected, root, args.allow_missing)
    if missing:
        for message in missing:
            print(f"error: {message}", file=sys.stderr)
        print(
            "error: refusing to run with missing benchmark suites; "
            "pass --allow-missing to skip them",
            file=sys.stderr,
        )
        return 2
    if not runnable:
        print("No runnable benchmark suites selected.", file=sys.stderr)
        return 0
    return run_suites(runnable, args, root)


if __name__ == "__main__":
    sys.exit(main())
