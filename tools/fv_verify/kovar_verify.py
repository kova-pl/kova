#!/usr/bin/env python3
"""FV-F8 (KOV-867) offline verification CLI (`list-goals` and `replay`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2
from tools.fv_verify.lean4_replay_checker import replay_lean4_file

DEFAULT_TARGETS = [
    ("compiler/hir_modal.kova", "hir_ref_subtype"),
    ("compiler/hir_modal.kova", "hir_adapt_ref"),
    ("compiler/hir_modal.kova", "hir_isolate_downgrades"),
    ("compiler/hir_modal.kova", "hir_modal_type_can_cross"),
    ("compiler/hir_modal.kova", "hir_modal_outlives"),
    ("compiler/hir_cfg.kova", "hir_cfg_unwind"),
]

LEAN_THEOREMS = [
    "KovarVerif.hir_ref_subtype_exact",
    "KovarVerif.no_privilege_escalation_to_mut",
    "KovarVerif.hir_adapt_ref_owned_stays_none",
    "KovarVerif.push_island_preserves_valid_forest",
    "KovarVerif.ownership_join_sound",
    "KovarVerif.core_if_wp_sound",
    "KovarVerif.core_assign_wp_sound",
]


def cmd_list_goals(repo_root: Path, worktree: str) -> dict[str, Any]:
    goals = []
    for rel, sym in DEFAULT_TARGETS:
        u = extract_stage1_unit_v2(repo_root, rel, sym)
        goals.append(
            {
                "goal_id": f"{worktree}:{rel}:{sym}",
                "symbol": sym,
                "source_file": rel,
                "lines": [u.line_start, u.line_end],
                "profile": u.profile,
                "coverage_complete": u.coverage_complete,
                "obligations": list(u.vc_obligations),
                "ir_digest": u.ir_digest(),
            }
        )
    return {"worktree": worktree, "goals": goals}


def cmd_replay(repo_root: Path, worktree: str) -> dict[str, Any]:
    lean_file = repo_root / "tools/fv_verify/lean4/KovarVerif.lean"
    res = replay_lean4_file(lean_file, LEAN_THEOREMS)
    return {"worktree": worktree, "lean4_replay": res}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kovar-verify")
    parser.add_argument("command", choices=("list-goals", "replay"))
    parser.add_argument("--worktree", default="default")
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[2]
    out = cmd_list_goals(repo_root, args.worktree) if args.command == "list-goals" else cmd_replay(repo_root, args.worktree)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return int(args.command == "replay" and not out["lean4_replay"]["accepted"])


if __name__ == "__main__":
    raise SystemExit(main())
