#!/usr/bin/env python3
"""FV-F7 (KOV-865) Independent Lean 4.14.0 kernel replay & `#print axioms` auditor."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

ALLOWED_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
FORBIDDEN_LEAN_AXIOMS = frozenset({"sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler"})


def find_lean_binary() -> str | None:
    for candidate in (shutil.which("lean"), str(Path.home() / ".elan/bin/lean")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def replay_lean4_file(lean_file: Path, expected_theorems: list[str]) -> dict[str, Any]:
    lean_bin = find_lean_binary()
    if not lean_bin:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_binary_not_installed"}

    if not expected_theorems:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "no_theorems_requested"}

    try:
        ver_proc = subprocess.run([lean_bin, "--version"], capture_output=True, text=True, timeout=15)
        lean_version = ver_proc.stdout.strip()
        if ver_proc.returncode or not lean_version:
            return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_version_failed"}
        proc = subprocess.run([lean_bin, str(lean_file)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_invocation_failed", "output": str(exc)}

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        return {"accepted": False, "evidence_kind": "unsupported", "lean_version": lean_version, "reason": "lean4_kernel_rejected_file", "output": combined}

    axioms_by_thm: dict[str, list[str]] = {}
    pat_deps = re.compile(r"^'([^']+)' depends on axioms: \[([^\]]*)\]$")
    pat_none = re.compile(r"^'([^']+)' does not depend on any axioms$")
    for line in combined.splitlines():
        line = line.strip()
        m1 = pat_deps.match(line)
        if m1:
            axioms_by_thm.setdefault(m1.group(1), []).extend(
                ax.strip() for ax in m1.group(2).split(",") if ax.strip()
            )
        else:
            m2 = pat_none.match(line)
            if m2:
                axioms_by_thm.setdefault(m2.group(1), [])

    reasons: list[str] = []
    for thm in expected_theorems:
        if thm not in axioms_by_thm:
            reasons.append(f"missing_axiom_audit:{thm}")
            continue
        for ax in axioms_by_thm[thm]:
            if ax in FORBIDDEN_LEAN_AXIOMS or ax not in ALLOWED_LEAN_AXIOMS:
                reasons.append(f"unauthorized_axiom:{thm}:{ax}")

    src_sha = hashlib.sha256(lean_file.read_bytes()).hexdigest()
    return {
        "accepted": len(reasons) == 0,
        "evidence_kind": "kernel_checked" if len(reasons) == 0 else "unsupported",
        "lean_version": lean_version,
        "lean_file": str(lean_file.name),
        "lean_source_sha256": src_sha,
        "theorems_audited": expected_theorems,
        "axioms_by_theorem": axioms_by_thm,
        "reasons": reasons,
    }


if __name__ == "__main__":
    f = Path(__file__).resolve().parent / "lean4/KovarVerif.lean"
    thms = [
        "KovarVerif.hir_ref_subtype_exact",
        "KovarVerif.no_privilege_escalation_to_mut",
        "KovarVerif.hir_adapt_ref_owned_stays_none",
        "KovarVerif.push_island_preserves_valid_forest",
        "KovarVerif.ownership_join_sound",
        "KovarVerif.core_if_wp_sound",
        "KovarVerif.core_assign_wp_sound",
    ]
    res = replay_lean4_file(f, thms)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    raise SystemExit(0 if res["accepted"] else 1)
