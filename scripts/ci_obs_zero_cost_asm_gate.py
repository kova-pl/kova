#!/usr/bin/env python3
# verify_cmd: python3 -B -m unittest -v tests/tooling/test_obs_ring_abi_parity.py tests/tooling/test_obs_zero_cost_asm_gate.py && python3 -B scripts/ci_obs_zero_cost_asm_gate.py && git diff --check
"""Check that observation modes add no instructions to ScopeArena fast paths.

The gate uses LLVM IR because it is available directly from ``kova build`` and
keeps the check independent of the host assembler and disassembler spelling.
The installed compiler may predate the ``--obs`` options. In that case the
gate reports a clean capability skip and leaves enforcement to a compiler that
supports both requested modes.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = ROOT / "tests/fixtures/obs_scope_arena_fast_path.kova"
DEFAULT_TARGETS = (
    "scope_arena_bump",
    "scope_arena_bump_typed",
    "scope_arena_reset_first_chunk",
)
FUNCTION_RE = re.compile(r"^\s*define\b.*?@(?:\"([^\"]+)\"|([A-Za-z0-9_.$-]+))\(")


class GateError(RuntimeError):
    """Raised when a supported compiler fails the zero-cost gate."""


def compiler_supports_obs(compiler: str) -> bool:
    """Return whether the compiler advertises the two observation modes."""

    result = subprocess.run(
        [compiler, "--help"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    help_text = f"{result.stdout}\n{result.stderr}"
    return "--obs=" in help_text


def _function_symbol(line: str) -> str | None:
    match = FUNCTION_RE.match(line)
    if match is None:
        return None
    return match.group(1) or match.group(2)


def _is_instruction(line: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith(";") or stripped == "}":
        return False
    if stripped.endswith(":"):
        return False
    return True


def instruction_counts(ir_text: str, targets: tuple[str, ...]) -> dict[str, int]:
    """Count LLVM IR instructions in functions whose symbols contain targets."""

    counts: dict[str, int] = {}
    active_target: str | None = None
    active_count = 0
    in_function = False

    for line in ir_text.splitlines():
        symbol = _function_symbol(line)
        if symbol is not None:
            if active_target is not None:
                counts[active_target] = active_count
            active_target = next(
                (target for target in sorted(targets, key=len, reverse=True) if target in symbol),
                None,
            )
            active_count = 0
            in_function = True
            continue
        if in_function and line.strip() == "}":
            if active_target is not None:
                counts[active_target] = active_count
            active_target = None
            in_function = False
            continue
        if in_function and active_target is not None and _is_instruction(line):
            active_count += 1

    if active_target is not None:
        counts[active_target] = active_count
    return counts


def compare_instruction_counts(
    off_ir: str, lite_ir: str, targets: tuple[str, ...]
) -> dict[str, dict[str, int]]:
    """Require identical instruction counts for every fast-path target."""

    off_counts = instruction_counts(off_ir, targets)
    lite_counts = instruction_counts(lite_ir, targets)
    report: dict[str, dict[str, int]] = {}
    missing = [target for target in targets if target not in off_counts or target not in lite_counts]
    if missing:
        raise GateError(f"LLVM output is missing gate target(s): {', '.join(missing)}")
    for target in targets:
        off = off_counts[target]
        lite = lite_counts[target]
        delta = lite - off
        report[target] = {"off": off, "lite": lite, "extra": delta}
        if delta != 0:
            raise GateError(
                f"{target} has {delta:+d} extra instruction(s) in --obs=lite relative to --obs=off"
            )
    return report


def _tail(path: Path, lines: int = 80) -> str:
    text = path.read_text(errors="replace").splitlines()
    return "\n".join(text[-lines:])


def build_variant(
    compiler: str,
    fixture: Path,
    mode: str,
    output: Path,
    log_path: Path,
) -> str:
    """Build one fixture variant synchronously and return its LLVM IR."""

    command = [compiler, "build", str(fixture), "--emit-llvm", "-O3", f"--obs={mode}", "-o", str(output)]
    with log_path.open("w") as log:
        result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False, timeout=300)
    if result.returncode != 0 or not output.is_file():
        detail = _tail(log_path)
        raise GateError(f"kova build failed for --obs={mode}\n{detail}")
    return output.read_text(errors="replace")


def run_gate(compiler: str, fixture: Path, targets: tuple[str, ...]) -> int:
    if not compiler_supports_obs(compiler):
        print("SKIP: compiler does not advertise --obs=off and --obs=lite")
        return 0
    if not fixture.is_file():
        raise GateError(f"ScopeArena gate fixture not found: {fixture}")

    with tempfile.TemporaryDirectory(prefix="kova-obs-gate-") as directory:
        work = Path(directory)
        off_ir = build_variant(compiler, fixture, "off", work / "off.ll", work / "off.log")
        lite_ir = build_variant(compiler, fixture, "lite", work / "lite.ll", work / "lite.log")
    report = compare_instruction_counts(off_ir, lite_ir, targets)
    for target, counts in report.items():
        print(f"PASS {target}: {counts['off']} instructions in both modes")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", default="kova")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--target", action="append", dest="targets", default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    targets = tuple(args.targets) if args.targets else DEFAULT_TARGETS
    try:
        return run_gate(args.compiler, args.fixture, targets)
    except (GateError, OSError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
