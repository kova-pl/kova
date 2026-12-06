"""FV2-08 (KOV-896): Full-Stack Formal Verification Sign-Off Gate (`P-KOV-89` / `90` / `91` / `100`).

Audits:
1. Live Lean 4.14.0 small-kernel replay across ALL 14 `.lean` modules in `tools/fv_verify/lean4/`
   (zero `sorryAx`, zero `Lean.ofReduceBool`, zero `Lean.trustCompiler`);
2. `.kova` (`tests/fv_kova_corpus/verified_algorithms.kova`) end-to-end Typed-HIR -> Z3 Proof DAG + Lean 4 replay;
3. Strict Zero-C/C++ file audit across `lane/fv-v04x-pure-kovar..HEAD`;
4. Strict Zero-Write-Scope-Collision audit against active `In Progress` Swarm issues (`KOV-883`, `885`, `886`, `887`).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from tools.fv_verify.kova_verify_cli import run_kova_verify_on_file
from tools.fv_verify.lean4_replay_checker import replay_lean4_file

CPP_EXTENSIONS = (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".inc")

SWARM_LOCKED_FILES = frozenset(
    {
        "stage1/driver_c_bindgen.keel",
        "stage1/driver_check.keel",
        "stage1/driver_cli.keel",
        "stage1/driver_doc.keel",
        "stage1/driver_fmt_lint.keel",
        "stage1/driver_lsp.keel",
        "stage1/driver_main.keel",
        "stage1/build_cas.keel",
        "stage1/build_dag.keel",
        "stage1/build_engine.keel",
        "stage1/build_fetch.keel",
        "stage1/build_manifest.keel",
        "stage1/build_script.keel",
        "stage1/obsd_main.keel",
        "CMakeLists.txt",
    }
)


def discover_lean_theorems(lean_path: Path) -> list[str]:
    text = lean_path.read_text(encoding="utf-8")
    ns_match = re.search(r"^\s*namespace\s+([A-Za-z0-9_.]+)", text, flags=re.MULTILINE)
    ns = ns_match.group(1) if ns_match else ""
    printed = re.findall(r"^\s*#print\s+axioms\s+([A-Za-z0-9_.]+)", text, flags=re.MULTILINE)
    out: list[str] = []
    for thm in printed:
        full = thm if ("." in thm or not ns) else f"{ns}.{thm}"
        out.append(full)
    return out


def run_full_stack_fv_signoff(repo_root: Path) -> dict[str, Any]:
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
    kova_res = run_kova_verify_on_file(kova_corpus, mode="verify", worktree="signoff")

    diff_proc = subprocess.run(
        ["git", "diff", "--name-only", "9590ca4..HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    changed_files = [ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()]
    cpp_touched = [f for f in changed_files if f.endswith(CPP_EXTENSIONS)]
    swarm_collisions = [
        f
        for f in changed_files
        if f in SWARM_LOCKED_FILES or f.startswith("src/") or f.startswith("rt/")
    ]

    all_lean_ok = all(a["accepted"] and a["evidence_kind"] == "kernel_checked" for a in lean_audits)
    kova_ok = kova_res["exit_code"] == 0 and kova_res["goals_proved"] == kova_res["goals_total"]
    gate_passed = bool(all_lean_ok and kova_ok and len(cpp_touched) == 0 and len(swarm_collisions) == 0)

    return {
        "gate_passed": gate_passed,
        "lean_module_count": len(lean_files),
        "lean_kernel_checked_theorems": total_theorems,
        "lean_audits": lean_audits,
        "kova_corpus_goals_proved": kova_res["goals_proved"],
        "changed_files_count": len(changed_files),
        "cpp_files_touched": cpp_touched,
        "swarm_write_collisions": swarm_collisions,
    }
