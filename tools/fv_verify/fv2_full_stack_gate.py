"""Replay the verification models, prove the source corpus, and audit the lane diff."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tools.fv_verify.kova_verify_cli import run_kova_verify_on_file
from tools.fv_verify.lean4_replay_checker import replay_lean4_file
from tools.fv_verify.repo_audit import changed_paths, native_paths

CORPUS_GOALS = 3


def discover_lean_theorems(lean_path: Path) -> list[str]:
    text = lean_path.read_text(encoding="utf-8")
    ns_match = re.search(r"^\s*namespace\s+([A-Za-z0-9_.]+)", text, flags=re.MULTILINE)
    ns = ns_match.group(1) if ns_match else ""
    printed = re.findall(r"^\s*#print\s+axioms\s+([A-Za-z0-9_.]+)", text, flags=re.MULTILINE)
    return list(dict.fromkeys(thm if "." in thm or not ns else f"{ns}.{thm}" for thm in printed))


def run_full_stack_fv_signoff(repo_root: Path) -> dict[str, Any]:
    lean_files = sorted((repo_root / "tools/fv_verify/lean4").glob("*.lean"))
    lean_audits = []
    for lean_file in lean_files:
        theorems = discover_lean_theorems(lean_file)
        result = replay_lean4_file(lean_file, theorems)
        lean_audits.append({"file": lean_file.name, "theorem_count": len(theorems), **result})

    kova_corpus = repo_root / "tests/fv_kova_corpus/verified_algorithms.kova"
    kova_result = run_kova_verify_on_file(kova_corpus, mode="verify", worktree="signoff")
    changed_files = changed_paths(repo_root)
    cpp_touched = native_paths(changed_files)
    scope_changes = [
        path for path in changed_files
        if not path.startswith(("compiler/", "std/contracts/", "tests/", "tools/fv_verify/"))
    ]
    all_lean_ok = len(lean_files) >= 14 and all(audit["accepted"] for audit in lean_audits)
    kova_ok = (
        kova_result["exit_code"] == 0
        and kova_result["goals_proved"] == kova_result["goals_total"] == CORPUS_GOALS
        and all(item["evidence_kind"] == "kernel_checked" for item in kova_result["results"])
    )

    return {
        "gate_passed": all_lean_ok and kova_ok and not cpp_touched and not scope_changes,
        "lean_module_count": len(lean_files),
        "lean_kernel_checked_theorems": sum(audit["theorem_count"] for audit in lean_audits if audit["accepted"]),
        "lean_audits": lean_audits,
        "kova_corpus_goals_proved": kova_result.get("goals_proved", 0),
        "kova_corpus_accepted": kova_ok,
        "changed_files_count": len(changed_files),
        "cpp_files_touched": cpp_touched,
        "out_of_scope_paths": scope_changes,
    }
