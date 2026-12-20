#!/usr/bin/env python3
"""Enforce the Wave 1A architecture cleanup invariants."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("compiler", "scripts", "tools")
FORBIDDEN = ("--emit-kir", "CBPIR_MOD_CLEANUP_PUSH_COMPAT")
FORBIDDEN_PATHS = ("experiments/compiler-rewrite", "kova/x/ui", "x/ui/")
KEEL_ENV = "keel_env_get(\"KEEL_"


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--", *SCAN_ROOTS],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return [ROOT / line for line in result.stdout.splitlines()]


def main() -> int:
    violations: list[str] = []
    for path in tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if path == ROOT / "scripts/check_arch_ratchet.py":
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            for token in FORBIDDEN:
                if token in line:
                    violations.append(f"{path.relative_to(ROOT)}:{line_number}: {token}")
            if path.parts[-2:] and path.parts[0] == "compiler" and KEEL_ENV in line:
                violations.append(f"{path.relative_to(ROOT)}:{line_number}: KEEL_ environment fallback")
    result = subprocess.run(["git", "ls-files"], cwd=ROOT, check=True,
                            capture_output=True, text=True)
    for name in result.stdout.splitlines():
        if any(token in name for token in FORBIDDEN_PATHS):
            violations.append(f"tracked path remains: {name}")
    if violations:
        print("architecture ratchet failed:", file=sys.stderr)
        print("\n".join(violations), file=sys.stderr)
        return 1
    print("architecture ratchet passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
