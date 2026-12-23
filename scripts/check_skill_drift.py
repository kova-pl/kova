#!/usr/bin/env python3
"""Check that the root Kova skill documents APIs present in std/."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_SKILL = Path(__file__).resolve().parents[1] / "skills" / "kova" / "SKILL.md"
DEFAULT_STD = Path(__file__).resolve().parents[1] / "std"

API_LINE = re.compile(r"^\s*-\s*`(?P<api>std\.[^`]+)`\s*$")
TABLE_LINE = re.compile(r"^\s*\|\s*`(?P<write>[^`]+)`[^|]*\|\s*`(?P<not>[^`]+)`[^|]*\|\s*$")
PACKAGE = re.compile(r"^\s*package\s+(?P<package>std(?:\.[A-Za-z_][\w]*)*)\s*$")
STRUCT = re.compile(r"^\s*pub\s+struct\s+(?P<name>[A-Za-z_][\w]*)")
IMPL = re.compile(r"^\s*impl(?:\s*\[[^]]+\])?\s+(?P<name>[A-Za-z_][\w]*)")
FUNCTION = re.compile(
    r"^\s*(?:pub\s+)?fn\s+(?P<name>[A-Za-z_][\w]*(?:\[[^]]+\])?)\s*"
    r"\((?P<params>[^)]*)\)\s*->\s*(?P<result>[^{}]+)\s*(?:\{.*)?$"
)


def _normalise_owner(name: str) -> str:
    return name.split("[", 1)[0]


def _normalise_signature(params: str, result: str) -> str:
    return f"({params.strip()}) -> {result.strip()}"


def collect_std_apis(std_root: Path) -> set[str]:
    """Return canonical fully qualified signatures from std source files."""
    found: set[str] = set()
    for source in sorted(std_root.rglob("*.kova")):
        package = None
        impl_name = None
        impl_depth = None
        brace_depth = 0
        for raw_line in source.read_text(encoding="utf-8").splitlines():
            package_match = PACKAGE.match(raw_line)
            if package_match:
                package = package_match.group("package")

            if package is None:
                brace_depth += raw_line.count("{") - raw_line.count("}")
                continue

            impl_match = IMPL.match(raw_line)
            if impl_match:
                impl_name = _normalise_owner(impl_match.group("name"))
                impl_depth = brace_depth

            function_match = FUNCTION.match(raw_line)
            if function_match:
                name = _normalise_owner(function_match.group("name"))
                signature = _normalise_signature(
                    function_match.group("params"), function_match.group("result")
                )
                if impl_name is not None and impl_depth is not None and brace_depth > impl_depth:
                    found.add(f"{package}.{impl_name}.{name}{signature}")
                else:
                    found.add(f"{package}.{name}{signature}")

            brace_depth += raw_line.count("{") - raw_line.count("}")
            if impl_depth is not None and brace_depth <= impl_depth:
                impl_name = None
                impl_depth = None
    return found


def parse_skill(skill_path: Path) -> tuple[list[str], list[str]]:
    positive: list[str] = []
    banned: list[str] = []
    in_table = False
    for raw_line in skill_path.read_text(encoding="utf-8").splitlines():
        api_match = API_LINE.match(raw_line)
        if api_match:
            positive.append(api_match.group("api"))
            continue
        if raw_line.strip().startswith("| Write |"):
            in_table = True
            continue
        if in_table:
            table_match = TABLE_LINE.match(raw_line)
            if table_match:
                banned.append(table_match.group("not"))
            elif raw_line.lstrip().startswith("## "):
                in_table = False
    return positive, banned


def validate(skill_path: Path = DEFAULT_SKILL, std_root: Path = DEFAULT_STD) -> list[str]:
    positive, banned = parse_skill(skill_path)
    available = collect_std_apis(std_root)
    errors: list[str] = []
    for api in positive:
        if api not in available:
            errors.append(f"documented API is absent from std: {api}")
    positive_set = set(positive)
    for pattern in banned:
        if pattern in positive_set:
            errors.append(f"banned form is also recommended as a positive API: {pattern}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill", type=Path, default=DEFAULT_SKILL)
    parser.add_argument("--std", type=Path, default=DEFAULT_STD)
    args = parser.parse_args(argv)
    errors = validate(args.skill, args.std)
    if errors:
        print("Kova skill drift detected:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(f"Kova skill matches {args.std}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
