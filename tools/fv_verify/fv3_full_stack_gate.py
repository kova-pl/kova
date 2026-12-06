#!/usr/bin/env python3
"""FV3-06 (KOV-910): Wave 3-6 Full-Stack Formal Verification Sign-Off Gate (`P-KOV-89/90/91/100/101`).

Audits:
1. Live Lean 4.14.0 small-kernel replay across ALL 20 `.lean` modules in `tools/fv_verify/lean4/`
   (`0 sorryAx`, `0 Lean.ofReduceBool`, `0 Lean.trustCompiler`);
2. `.kova` (`tests/fv_kova_corpus/verified_algorithms.kova`) end-to-end Typed-HIR -> Z3 + Lean 4 replay;
3. Read-only `std/math/math.keel` universal `BV64` Autoharness (`0` modifications to `std/**` in Wave 6);
4. Strict Zero-Fundamental-Syntax-Change audit (`stage1/lexer.keel`, `stage1/parser.keel`,
   `stage1/syntax.keel`, `stage1/annotations.keel` have `0` diff lines across `9590ca4..HEAD`);
5. Strict Zero-C/C++ file audit (`0` `.c/.cc/.cpp/.cxx/.h/.hpp/.inc` files across `9590ca4..HEAD`);
6. Strict Zero-Write-Scope-Collision audit against active Swarm issues (`KOV-878`..`903`).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from tools.fv_verify.fv2_full_stack_gate import CPP_EXTENSIONS, SWARM_LOCKED_FILES, discover_lean_theorems
from tools.fv_verify.kova_verify_cli import run_kova_verify_on_file
from tools.fv_verify.lean4_replay_checker import replay_lean4_file
from tools.fv_verify.std_autoharness import run_bv64_autoharness_on_std_math

FUNDAMENTAL_SYNTAX_FILES = frozenset(
    {
        "stage1/lexer.keel",
        "stage1/parser.keel",
        "stage1/syntax.keel",
        "stage1/annotations.keel",
    }
)

SWARM_WAVE6_PREFIXES = (
    "src/",
    "rt/",
    "std/archive/",
    "std/collections/",
    "std/compress/",
    "std/fs/",
    "std/http/",
    "std/iter/",
    "std/math/",
    "std/net/",
    "std/path/",
    "std/schema/",
    "std/semver/",
    "std/sync/",
    "std/time/",
    "std/unicode/",
    "docs/",
    "tools/doc/",
    "tools/lsp/",
    "tools/registry/",
    "tests/dwu/",
)

SWARM_WAVE6_FILES = SWARM_LOCKED_FILES | frozenset(
    {
        "stage1/build_options.keel",
        "tests/stage1_conformance/build_cas_options_test.keel",
    }
)


def run_fv3_full_stack_signoff(repo_root: Path) -> dict[str, Any]:
    lean_dir = repo_root / "tools/fv_verify/lean4"
    lean_files = sorted(lean_dir.glob("*.lean"))
    lean_audits: list[dict[str, Any]] = []
    total_theorems = 0

    for lf in lean_files:
        thms = discover_lean_theorems(lf)
        res = replay_lean4_file(lf, thms)
        total_theorems += len(thms)
        lean_audits.append(
            {
                "file": lf.name,
                "theorem_count": len(thms),
                "accepted": res["accepted"],
                "evidence_kind": res["evidence_kind"],
                "reasons": res.get("reasons", []),
            }
        )

    kova_corpus = repo_root / "tests/fv_kova_corpus/verified_algorithms.kova"
    kova_res = run_kova_verify_on_file(kova_corpus, mode="verify", worktree="fv3_signoff")
    std_res = run_bv64_autoharness_on_std_math(repo_root)

    diff_proc = subprocess.run(
        ["git", "diff", "--name-only", "9590ca4..HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    changed_files = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]

    wave6_diff = subprocess.run(
        ["git", "diff", "--name-only", "5dabca1..HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    wave6_files = [ln.strip() for ln in wave6_diff.stdout.splitlines() if ln.strip()]
    wave6_std_touched = [f for f in wave6_files if f.startswith("std/")]

    cpp_touched = [f for f in changed_files if f.endswith(CPP_EXTENSIONS)]
    syntax_touched = [f for f in changed_files if f in FUNDAMENTAL_SYNTAX_FILES]
    swarm_collisions = [
        f
        for f in changed_files
        if f in SWARM_WAVE6_FILES or f.startswith(SWARM_WAVE6_PREFIXES)
    ] + wave6_std_touched

    all_lean_ok = len(lean_files) >= 20 and all(
        a["accepted"] and a["evidence_kind"] == "kernel_checked" and a["theorem_count"] >= 1
        for a in lean_audits
    )
    kova_ok = kova_res["exit_code"] == 0 and kova_res["goals_proved"] == kova_res["goals_total"]
    std_ok = bool(std_res["accepted"] and std_res["readonly_preserved"])

    gate_passed = bool(
        all_lean_ok
        and kova_ok
        and std_ok
        and len(cpp_touched) == 0
        and len(syntax_touched) == 0
        and len(swarm_collisions) == 0
    )

    return {
        "gate_passed": gate_passed,
        "lean_module_count": len(lean_files),
        "lean_kernel_checked_theorems": total_theorems,
        "lean_audits": lean_audits,
        "kova_corpus_goals_proved": kova_res["goals_proved"],
        "std_autoharness_accepted": std_ok,
        "changed_files_count": len(changed_files),
        "wave6_changed_files_count": len(wave6_files),
        "cpp_files_touched": cpp_touched,
        "fundamental_syntax_files_touched": syntax_touched,
        "swarm_write_collisions": swarm_collisions,
    }
