#!/usr/bin/env python3
"""DEPRECATED — Offline Python regex source-contract CLI shell for .kova files.

SUPERSEDED BY: native in-compiler `kova verify` (`compiler/verify/` + `compiler/driver_verify.kova`),
which operates directly on real compiler `TypedHir` + `HirContract` with Z3 (`QF_BV`/`QF_ABV`).
Retained temporarily only for legacy unit-test compatibility.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tools.fv_verify.typed_hir_bridge import export_typed_hir_unit, verify_from_typed_hir_payload


def split_contract_functions_in_file(text: str) -> list[str]:
    """Extract all `@requires` / `@ensures` annotated functions from a `.kova` module."""
    lines = text.splitlines()
    units: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("@requires(") or s.startswith("@ensures("):
            start = i
            while i < len(lines) and not (lines[i].strip().startswith("fn ") or lines[i].strip().startswith("pub fn ")):
                i += 1
            if i >= len(lines):
                break
            depth = 0
            started_brace = False
            while i < len(lines):
                opens = lines[i].count("{")
                closes = lines[i].count("}")
                if opens > 0:
                    started_brace = True
                depth += opens - closes
                i += 1
                if started_brace and depth == 0:
                    break
            units.append("\n".join(lines[start:i]))
            continue
        i += 1
    return units


def run_kova_verify_on_file(
    file_path: Path,
    *,
    mode: str = "verify",
    worktree: str = "default",
) -> dict[str, Any]:
    if mode not in ("verify", "list-goals", "emit-typed-hir"):
        return {"exit_code": 2, "error": f"unsupported_mode:{mode}"}
    if file_path.suffix != ".kova":
        return {"exit_code": 2, "error": f"unsupported_file_extension:{file_path.suffix}"}

    try:
        raw = file_path.read_text(encoding="utf-8")
        # Comment-form contracts also compile with the frozen language syntax.
        source = "\n".join(
            line.lstrip()[3:] if line.lstrip().startswith("// @") else line
            for line in raw.splitlines()
        )
        fn_chunks = split_contract_functions_in_file(source)
        hir_units = [export_typed_hir_unit(ch, package=file_path.stem, source_file=file_path.name) for ch in fn_chunks]
    except (OSError, ValueError) as exc:
        return {"exit_code": 2, "error": str(exc)}
    if not hir_units and mode == "verify":
        return {"exit_code": 2, "error": "no_contract_goals", "goals_total": 0, "goals_proved": 0}

    if mode == "emit-typed-hir":
        return {"exit_code": 0, "worktree": worktree, "typed_hir_units": hir_units}

    if mode == "list-goals":
        goals = [
            {
                "goal_id": f"{worktree}:{u['symbol_id']}",
                "fn_name": u["fn_name"],
                "has_while_loop": u["effects"]["has_while_loop"],
                "type_table_sha256": u["type_table_sha256"],
            }
            for u in hir_units
        ]
        return {"exit_code": 0, "worktree": worktree, "goals": goals}

    results = [verify_from_typed_hir_payload(u) for u in hir_units]
    proved = sum(1 for r in results if r.get("accepted"))
    failed = len(results) - proved
    return {
        "exit_code": 0 if failed == 0 else 10,
        "worktree": worktree,
        "source_file": str(file_path.name),
        "goals_total": len(results),
        "goals_proved": proved,
        "goals_failed": failed,
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="kova-verify")
    ap.add_argument("target", help="Path to .kova file")
    ap.add_argument("--mode", choices=("verify", "list-goals", "emit-typed-hir"), default="verify")
    ap.add_argument("--worktree", default="default")
    args = ap.parse_args(argv)
    out = run_kova_verify_on_file(Path(args.target), mode=args.mode, worktree=args.worktree)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return int(out["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
