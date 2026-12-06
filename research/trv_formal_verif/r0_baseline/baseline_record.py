#!/usr/bin/env python3
"""TRV-R0 (KOV-842) deterministic baseline collector and support matrix generator."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


HISTORICAL_VERIF_SHA = "e78f88f0c54b895bae99b7d943f56e5ee5b7a4e2"
EXPECTED_MAIN_SHA = "8bea5cd6179acd7510cce291e7e3dad055606f1b"


def _run_cmd(cmd: list[str], cwd: Path | None = None) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return {
            "cmd": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {
            "cmd": cmd,
            "returncode": -1,
            "stdout": "",
            "stderr": str(exc),
        }


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _detect_tool(name: str, version_args: list[str]) -> dict[str, Any]:
    resolved = shutil.which(name)
    if not resolved:
        return {"available": False, "path": None, "version": None}
    res = _run_cmd([resolved, *version_args])
    ver = res["stdout"].splitlines()[0] if res["stdout"] else res["stderr"]
    return {"available": res["returncode"] == 0, "path": resolved, "version": ver}


def _detect_z3py() -> dict[str, Any]:
    try:
        import z3  # type: ignore

        return {"available": True, "version": z3.get_version_string()}
    except Exception as exc:  # pragma: no cover
        return {"available": False, "version": None, "error": str(exc)}


def collect_baseline(repo_root: Path) -> dict[str, Any]:
    """Collect live verifiable baseline evidence from repo_root and host toolchain."""
    head_res = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_root)
    branch_res = _run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root)
    main_res = _run_cmd(["git", "rev-parse", "main"], cwd=repo_root)
    dirty_res = _run_cmd(["git", "status", "--porcelain"], cwd=repo_root)

    key_files = [
        "stage1/hir.keel",
        "stage1/hir_modal.keel",
        "stage1/hir_cfg.keel",
        "stage1/annotation_recipes.keel",
    ]
    source_digests = {
        rel: {
            "exists": (repo_root / rel).is_file(),
            "sha256": _sha256_file(repo_root / rel),
        }
        for rel in key_files
    }

    obs_hunt_present_on_main = (repo_root / "scripts/obs_hunt/kir_vc.py").is_file()

    tools = {
        "python3": {"available": True, "path": sys.executable, "version": sys.version.split()[0]},
        "z3_cli": _detect_tool("z3", ["--version"]),
        "z3py": _detect_z3py(),
        "lean": _detect_tool("lean", ["--version"]),
        "lake": _detect_tool("lake", ["--version"]),
        "why3": _detect_tool("why3", ["--version"]),
        "cvc5": _detect_tool("cvc5", ["--version"]),
        "alive_tv": _detect_tool("alive-tv", ["--version"]),
        "cmake": _detect_tool("cmake", ["--version"]),
    }

    support_matrix = [
        {
            "capability": "comment_contract_parser_kir_vc",
            "main_status": "absent_on_main" if not obs_hunt_present_on_main else "present",
            "historical_sha": HISTORICAL_VERIF_SHA,
            "historical_evidence": "scripts/obs_hunt/kir_vc.py (61628B)",
            "scope_notes": (
                "Historical PoC only: adjacent comment contracts, restricted Bool/Int, "
                "simple scalar while, local ownership/cleanup, limited same-file calls. "
                "Lacks general arithmetic/field/index/old/quantifiers/spec functions."
            ),
        },
        {
            "capability": "qf_lia_smt_backend",
            "main_status": "absent_on_main" if not obs_hunt_present_on_main else "present",
            "historical_sha": HISTORICAL_VERIF_SHA,
            "historical_evidence": "scripts/obs_hunt/vc_backends.py (111121B)",
            "scope_notes": (
                "Historical QF_LIA only; Why3 abstract val prelude and SMT unsat core "
                "are NOT independent kernel proofs of actual implementation."
            ),
        },
        {
            "capability": "proof_artifacts_and_cas_cache",
            "main_status": "absent_on_main" if not obs_hunt_present_on_main else "present",
            "historical_sha": HISTORICAL_VERIF_SHA,
            "historical_evidence": "scripts/obs_hunt/proof_artifacts.py (90466B)",
            "scope_notes": "Retain provenance/scope/dependency/cache/failure-state design for R6.",
        },
        {
            "capability": "struct_invariant_runtime_validate",
            "main_status": "runtime_validate_only",
            "main_evidence": "stage1/annotation_recipes.keel:246-256",
            "scope_notes": (
                "Synthesizes ordinary runtime validate() check (`__keel_invariant_check`); "
                "distinct from static object invariants and loop induction invariants."
            ),
        },
        {
            "capability": "bmeta_typed_proof_summary",
            "main_status": "missing_typed_proof_summary",
            "main_evidence": "stage1/annotation_recipes.keel",
            "scope_notes": (
                ".bmeta stores annotation metadata, but lacks typed logic AST and "
                "verifiable proof receipts."
            ),
        },
        {
            "capability": "real_stage1_verification_targets",
            "main_status": "present_on_main",
            "main_evidence": (
                "stage1/hir_modal.keel:124 (hir_ref_subtype), :129 (hir_adapt_ref), "
                ":388 (hir_modal_outlives); stage1/hir_cfg.keel:207 (hir_cfg_unwind), "
                ":246 (hir_cfg_leave)"
            ),
            "scope_notes": "Concrete self-hosted compiler functions available for R2-R10 extraction.",
        },
    ]

    trivet_paper = {
        "citation": "Trivet, arXiv:2609.19583v1",
        "preprint_date": "2026-09-17",
        "artifact_status": "unavailable_in_offline_sandbox",
        "license_verified": False,
        "semantic_subset_note": (
            "Restricted LLVM integer/loop subset; does NOT automatically cover Kovar "
            "modal heap, cleanup traces, or concurrency. Paper metrics are motivation only, "
            "not Kovar adoption evidence."
        ),
    }

    project_responsibilities = {
        "P-KOV-89": {
            "name": "Kovar 形式化验证研究 — Trivet 风格的 Agent 证明与验证编译",
            "issues": "KOV-842 .. KOV-858 (R0-R16)",
            "role": "Isolated PoC, corpus/oracle, scaffold/checker research, capability-level ADR.",
        },
        "P-KOV-90": {
            "name": "Kovar 形式化验证 — 语言契约与验证编译基础",
            "issues": "FV-F0 .. FV-F7 (KOV-859+)",
            "role": "Production language contracts, verification compilation, generic proof receipts (gated on P-KOV-89 ADR).",
        },
        "P-KOV-91": {
            "name": "Kovar 编译器证明 — 安全事实、区域与清理语义",
            "issues": "CPA-C0+",
            "role": "Permissions, region forest, abstract analysis, cleanup theorems and fact consumption.",
        },
    }

    preregistered_budget = {
        "per_case_wall_seconds": 900,
        "per_case_total_tokens": 50000,
        "per_case_solver_rss_mib": 2048,
        "per_case_max_proof_repairs": 3,
        "agent_independent_runs_per_task": 3,
        "pilot_target_pairs": "8-12",
        "formal_holdout_target": "24 positive + 24 negative (stratified; report shortfall honestly)",
        "paid_batch_runs_executed_in_r0": False,
    }

    return {
        "schema_version": "trv.baseline_record.v1",
        "issue": "KOV-842",
        "repo": "jihuayu/keel",
        "git": {
            "head_sha": head_res["stdout"],
            "main_sha": main_res["stdout"],
            "expected_main_sha": EXPECTED_MAIN_SHA,
            "main_matches_trv00": main_res["stdout"] == EXPECTED_MAIN_SHA,
            "branch": branch_res["stdout"],
            "historical_verification_sha": HISTORICAL_VERIF_SHA,
            "obs_hunt_present_on_main": obs_hunt_present_on_main,
            "working_tree_dirty": bool(dirty_res["stdout"]),
        },
        "host": {
            "os": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
        },
        "tools": tools,
        "source_digests": source_digests,
        "support_matrix": support_matrix,
        "trivet_paper": trivet_paper,
        "project_responsibilities": project_responsibilities,
        "preregistered_budget": preregistered_budget,
        "reproduce_command": "python3 research/trv_formal_verif/r0_baseline/baseline_record.py --write",
    }


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    repo_root = Path(__file__).resolve().parents[3]
    record = collect_baseline(repo_root)
    out_path = Path(__file__).resolve().parent / "baseline_record.json"
    if "--write" in args:
        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"Wrote {out_path}")
    else:
        print(json.dumps(record, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
