#!/usr/bin/env python3
"""FV-F7 (KOV-865) Independent Lean 4.14.0 kernel replay & `#print axioms` auditor."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ALLOWED_LEAN_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
FORBIDDEN_LEAN_AXIOMS = frozenset({"sorryAx", "Lean.ofReduceBool", "Lean.trustCompiler"})


def find_lean_binary() -> str | None:
    for candidate in (shutil.which("lean"), str(Path.home() / ".elan/bin/lean")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


def replay_lean4_file(lean_file: Path, expected_theorems: list[str]) -> dict[str, Any]:
    """Replay trusted Lean source and audit its exported declarations independently."""
    lean_bin = find_lean_binary()
    if not lean_bin:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_binary_not_installed"}

    if not expected_theorems:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "no_theorems_requested"}
    if any(not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name) for name in expected_theorems):
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "invalid_theorem_name"}

    try:
        ver_proc = subprocess.run([lean_bin, "--version"], capture_output=True, text=True, timeout=15)
        lean_version = ver_proc.stdout.strip()
        if ver_proc.returncode or not lean_version:
            return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_version_failed"}
        source = lean_file.read_bytes()
        with tempfile.TemporaryDirectory(prefix="keel-lean-") as directory:
            work = Path(directory)
            (work / "KeelProof.lean").write_bytes(source)
            lean_path = os.pathsep.join(filter(None, (str(work), os.environ.get("LEAN_PATH"))))
            env = {**os.environ, "LEAN_PATH": lean_path}
            compiled = subprocess.run(
                [lean_bin, "-o", "KeelProof.olean", "KeelProof.lean"],
                cwd=work, env=env, capture_output=True, text=True, timeout=60,
            )
            if compiled.returncode != 0:
                return {
                    "accepted": False, "evidence_kind": "unsupported", "lean_version": lean_version,
                    "reason": "lean4_kernel_rejected_file", "output": compiled.stdout + compiled.stderr,
                }
            audit = "\n".join(["import KeelProof", *(f"#print axioms {t}" for t in expected_theorems), ""])
            (work / "Audit.lean").write_text(audit, encoding="utf-8")
            proc = subprocess.run(
                [lean_bin, "Audit.lean"], cwd=work, env=env, capture_output=True, text=True, timeout=60,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"accepted": False, "evidence_kind": "unsupported", "reason": "lean4_invocation_failed", "output": str(exc)}

    combined = (proc.stdout + "\n" + proc.stderr).strip()
    if proc.returncode != 0:
        return {"accepted": False, "evidence_kind": "unsupported", "lean_version": lean_version, "reason": "lean4_axiom_audit_failed", "output": combined}

    axioms_by_thm: dict[str, list[str]] = {}
    pat_deps = re.compile(r"^'([^']+)' depends on axioms: \[([^\]]*)\]$", re.MULTILINE)
    pat_none = re.compile(r"^'([^']+)' does not depend on any axioms$", re.MULTILINE)
    for theorem, deps in pat_deps.findall(combined):
        axioms_by_thm.setdefault(theorem, []).extend(ax.strip() for ax in deps.split(",") if ax.strip())
    for theorem in pat_none.findall(combined):
        axioms_by_thm.setdefault(theorem, [])

    reasons: list[str] = []
    for thm in expected_theorems:
        if thm not in axioms_by_thm:
            reasons.append(f"missing_axiom_audit:{thm}")
            continue
        for ax in axioms_by_thm[thm]:
            if ax in FORBIDDEN_LEAN_AXIOMS or ax not in ALLOWED_LEAN_AXIOMS:
                reasons.append(f"unauthorized_axiom:{thm}:{ax}")

    src_sha = hashlib.sha256(source).hexdigest()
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
