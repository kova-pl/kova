#!/usr/bin/env python3
"""Check the 13 Kova 0.5.3 Compiler v2 architectural ratchets (SDD-06 §11).

Supports two modes:
  - baseline: allows existing documented baseline debt up to non-increasing ceilings
              (measured at integration commit cd2126bfb), failing on any regression.
  - enforce:  enforces final v2 clean-slate gates (zero retired markers and required
              v2 contracts present).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[1]

# Baseline ceilings recorded at integration base cd2126bfb.
# Ratchets are strictly non-increasing: lower these constants as extractions land.
BASELINE_LIMITS = {
    "root_kova_files": 228,
    "root_kova_loc": 217298,
    "pkg_exports_merge_from": 12,
    "kqex_v15": 1,
    "bmeta_json": 2,
    "ctj1_refs": 4,
    "kth1_refs": 12,
    "persistent_test_host_refs": 9,
    "exec_mem_stage1_imports": 0,
    "legacy_bootstrap_flags": 0,
    "bootstrap_20261224_refs": 10,
}

SEMANTIC_PROJECTIONS = (
    "NameSetDigest",
    "SignatureDigest",
    "LayoutDigest",
    "OwnershipDigest",
    "BorrowDigest",
    "EffectDigest",
    "TemplateDigest",
    "ImplSetDigest",
    "ContractDigest",
    "ProofDigest",
    "BodyDigest",
    "CodegenDigest",
    "DebugDigest",
)

SOURCE_SUFFIXES = frozenset({".kova", ".c", ".h", ".cpp", ".cmake", ".py", ".sh"})


def _scan_regex(
    root: Path,
    subdirs: tuple[str, ...],
    pattern: str,
    *,
    exclude_comments: bool = True,
    exclude_substrings: tuple[str, ...] = (),
) -> list[str]:
    rx = re.compile(pattern)
    hits: list[str] = []
    for sub in subdirs:
        base = root / sub
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
                continue
            rel = path.relative_to(root).as_posix()
            if any(part in rel for part in exclude_substrings):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.lstrip()
                if exclude_comments and (
                    stripped.startswith("//") or stripped.startswith("#")
                ):
                    continue
                if rx.search(line):
                    hits.append(f"{rel}:{lineno}")
    return hits


def _result(
    ratchet_id: str,
    name: str,
    owner: str,
    starts: str,
    mode: str,
    *,
    metrics: dict,
    limits: dict,
    violations: list[str],
    has_baseline_debt: bool = False,
) -> dict:
    passed = not violations
    if not passed:
        status = "fail"
    elif mode == "baseline" and has_baseline_debt:
        status = "baseline"
    else:
        status = "pass"
    return {
        "id": ratchet_id,
        "name": name,
        "owner": owner,
        "starts": starts,
        "mode": mode,
        "status": status,
        "passed": passed,
        "metrics": metrics,
        "limits": limits,
        "violations": violations,
    }


def _check_r01_module_boundaries(root: Path, mode: str) -> dict:
    forbidden_imports = _scan_regex(
        root,
        ("compiler",),
        r"^\s*(?:pub\s+)?(?:lazy\s+)?import\s+core(?:\.|\b)",
    )
    stage1_direct_llvm = _scan_regex(
        root,
        ("compiler/direct_common", "compiler/direct_aarch64", "compiler/direct_x86_64"),
        r"^\s*(?:pub\s+)?import\s+.*(?:llvm_bridge|llvm_lower)",
    )
    violations = []
    if forbidden_imports:
        violations.append(f"retired core imports found: {forbidden_imports[:5]}")
    if stage1_direct_llvm:
        violations.append(f"direct backend imports LLVM modules: {stage1_direct_llvm[:5]}")
    return _result(
        "R01",
        "Module boundaries",
        "A",
        "V0",
        mode,
        metrics={
            "retired_core_imports": len(forbidden_imports),
            "direct_backend_llvm_imports": len(stage1_direct_llvm),
        },
        limits={"retired_core_imports": 0, "direct_backend_llvm_imports": 0},
        violations=violations,
    )


def _check_r02_root_monolith(root: Path, mode: str) -> dict:
    compiler_dir = root / "compiler"
    files = sorted(compiler_dir.glob("*.kova")) if compiler_dir.is_dir() else []
    file_count = len(files)
    loc = sum(
        p.read_text(encoding="utf-8", errors="replace").count("\n")
        for p in files
    )
    max_files = BASELINE_LIMITS["root_kova_files"]
    max_loc = BASELINE_LIMITS["root_kova_loc"]
    violations = []
    if file_count > max_files:
        violations.append(f"root compiler .kova files {file_count} > limit {max_files}")
    if loc > max_loc:
        violations.append(f"root compiler .kova LOC {loc} > limit {max_loc}")
    return _result(
        "R02",
        "Root monolith",
        "A/L",
        "V0",
        mode,
        metrics={"root_kova_files": file_count, "root_kova_loc": loc},
        limits={"max_root_kova_files": max_files, "max_root_kova_loc": max_loc},
        violations=violations,
        has_baseline_debt=file_count > 0,
    )


def _check_r03_memory_hygiene(root: Path, mode: str) -> dict:
    hygiene_script = root / "scripts/check_compiler_mem_hygiene.py"
    host_setenv = _scan_regex(
        root,
        ("compiler",),
        r"\bhost_setenv\s*\(",
    )
    violations = []
    if host_setenv:
        violations.append(f"forbidden host_setenv calls in compiler/: {host_setenv[:5]}")
    if mode == "enforce" and not hygiene_script.is_file():
        violations.append("missing scripts/check_compiler_mem_hygiene.py")
    return _result(
        "R03",
        "Memory hygiene",
        "B",
        "V0",
        mode,
        metrics={
            "host_setenv_calls": len(host_setenv),
            "hygiene_script_present": hygiene_script.is_file(),
        },
        limits={"host_setenv_calls": 0},
        violations=violations,
    )


def _check_r04_immutable_publication(root: Path, mode: str) -> dict:
    emit_kir = _scan_regex(
        root,
        ("compiler",),
        r"\"--emit-kir\"",
    )
    violations = []
    if emit_kir:
        violations.append(f"retired --emit-kir flag referenced in compiler/: {emit_kir[:5]}")
    return _result(
        "R04",
        "Immutable publication",
        "B/C",
        "V1",
        mode,
        metrics={"retired_emit_kir_refs": len(emit_kir)},
        limits={"retired_emit_kir_refs": 0},
        violations=violations,
    )


def _check_r05_request_lifecycle(root: Path, mode: str) -> dict:
    session_files = [
        "compiler/daemon_session.kova",
        "compiler/daemon_scheduler.kova",
        "compiler/daemon_worker.kova",
    ]
    missing = [rel for rel in session_files if not (root / rel).is_file()]
    violations = []
    if mode == "enforce" and missing:
        violations.append(f"missing daemon lifecycle modules: {missing}")
    return _result(
        "R05",
        "Request lifecycle",
        "A",
        "V1",
        mode,
        metrics={"present_modules": len(session_files) - len(missing), "missing_modules": missing},
        limits={"missing_modules": 0 if mode == "enforce" else len(session_files)},
        violations=violations,
        has_baseline_debt=bool(missing),
    )


def _check_r06_query_soundness(root: Path, mode: str) -> dict:
    found = [
        proj
        for proj in SEMANTIC_PROJECTIONS
        if _scan_regex(root, ("compiler",), rf"\b{re.escape(proj)}\b", exclude_comments=False)
    ]
    missing = [p for p in SEMANTIC_PROJECTIONS if p not in found]
    violations = []
    if mode == "enforce" and missing:
        violations.append(f"missing semantic projection digests: {missing}")
    return _result(
        "R06",
        "Query soundness",
        "C/E",
        "V2",
        mode,
        metrics={"projections_present": len(found), "projections_total": len(SEMANTIC_PROJECTIONS)},
        limits={"min_projections_present": len(SEMANTIC_PROJECTIONS) if mode == "enforce" else 0},
        violations=violations,
        has_baseline_debt=bool(missing),
    )


def _check_r07_indexed_metadata_cas(root: Path, mode: str) -> dict:
    merge_hits = _scan_regex(root, ("compiler",), r"PkgExports[^\n]*merge_from|\.merge_from\(")
    kqex_hits = _scan_regex(root, ("compiler",), r"KQEX[^\n]{0,16}(?:15|v15)")
    bmeta_json_hits = _scan_regex(root, ("compiler",), r"\.bmeta\b[^\n]*json|json[^\n]*\.bmeta\b")

    limits = {
        "pkg_exports_merge_from": 0 if mode == "enforce" else BASELINE_LIMITS["pkg_exports_merge_from"],
        "kqex_v15": 0 if mode == "enforce" else BASELINE_LIMITS["kqex_v15"],
        "bmeta_json": 0 if mode == "enforce" else BASELINE_LIMITS["bmeta_json"],
    }
    violations = []
    if len(merge_hits) > limits["pkg_exports_merge_from"]:
        violations.append(
            f"PkgExports.merge_from count {len(merge_hits)} > {limits['pkg_exports_merge_from']}: {merge_hits[:5]}"
        )
    if len(kqex_hits) > limits["kqex_v15"]:
        violations.append(
            f"KQEX v15 count {len(kqex_hits)} > {limits['kqex_v15']}: {kqex_hits[:5]}"
        )
    if len(bmeta_json_hits) > limits["bmeta_json"]:
        violations.append(
            f"JSON .bmeta count {len(bmeta_json_hits)} > {limits['bmeta_json']}: {bmeta_json_hits[:5]}"
        )
    has_debt = bool(merge_hits or kqex_hits or bmeta_json_hits)
    return _result(
        "R07",
        "Indexed metadata and CAS",
        "C",
        "V2",
        mode,
        metrics={
            "pkg_exports_merge_from": len(merge_hits),
            "kqex_v15": len(kqex_hits),
            "bmeta_json": len(bmeta_json_hits),
        },
        limits=limits,
        violations=violations,
        has_baseline_debt=has_debt,
    )


def _check_r08_pir_schema(root: Path, mode: str) -> dict:
    compat_hits = _scan_regex(
        root,
        ("compiler", "scripts"),
        r"\bCBPIR_MOD_CLEANUP_PUSH_COMPAT\b",
        exclude_substrings=("check_arch_ratchet.py", "check_v2_ratchets.py"),
    )
    parity_test = root / "tests/tooling/test_cbpir_schema_parity.py"
    violations = []
    if compat_hits:
        violations.append(f"retired CBPIR_MOD_CLEANUP_PUSH_COMPAT found: {compat_hits[:5]}")
    if mode == "enforce" and not parity_test.is_file():
        violations.append("missing tests/tooling/test_cbpir_schema_parity.py")
    return _result(
        "R08",
        "PIR and schema",
        "G",
        "V2",
        mode,
        metrics={
            "retired_cbpir_compat_refs": len(compat_hits),
            "schema_parity_test_present": parity_test.is_file(),
        },
        limits={"retired_cbpir_compat_refs": 0},
        violations=violations,
    )


def _check_r09_backend_boundaries(root: Path, mode: str) -> dict:
    exec_mem_imports = _scan_regex(
        root,
        ("compiler",),
        r"^\s*(?:pub\s+)?import\s+.*exec_mem",
        exclude_substrings=("ct_jit/worker/",),
    )
    exec_mmap_stage1 = _scan_regex(
        root,
        ("compiler",),
        r"\b(?:PROT_EXEC|PAGE_EXECUTE|PAGE_EXECUTE_READWRITE|MAP_JIT)\b",
        exclude_substrings=("ct_jit/worker/",),
    )
    limit = 0 if mode == "enforce" else BASELINE_LIMITS["exec_mem_stage1_imports"]
    violations = []
    if len(exec_mem_imports) > limit:
        violations.append(f"Stage-1 exec_mem imports {len(exec_mem_imports)} > {limit}: {exec_mem_imports[:5]}")
    if exec_mmap_stage1:
        violations.append(f"Stage-1 executable memory flags found: {exec_mmap_stage1[:5]}")
    return _result(
        "R09",
        "Backend boundaries",
        "H",
        "V0",
        mode,
        metrics={
            "exec_mem_stage1_imports": len(exec_mem_imports),
            "exec_mmap_stage1_flags": len(exec_mmap_stage1),
        },
        limits={"exec_mem_stage1_imports": limit, "exec_mmap_stage1_flags": 0},
        violations=violations,
    )


def _check_r10_proof_diagnostics(root: Path, mode: str) -> dict:
    registry = root / "compiler/diagnostics/registry.kova"
    violations = []
    if mode == "enforce" and not registry.is_file():
        violations.append("missing compiler/diagnostics/registry.kova")
    return _result(
        "R10",
        "Proof and diagnostics",
        "F/D",
        "V2",
        mode,
        metrics={"diagnostics_registry_present": registry.is_file()},
        limits={"diagnostics_registry_required": mode == "enforce"},
        violations=violations,
        has_baseline_debt=not registry.is_file(),
    )


def _check_r11_ct_confinement(root: Path, mode: str) -> dict:
    ctj1_hits = _scan_regex(root, ("compiler",), r"\bCTJ1\b")
    ctj2_hits = _scan_regex(root, ("compiler",), r"\bCTJ2\b", exclude_comments=False)
    limit = 0 if mode == "enforce" else BASELINE_LIMITS["ctj1_refs"]
    violations = []
    if len(ctj1_hits) > limit:
        violations.append(f"CTJ1 references {len(ctj1_hits)} > {limit}: {ctj1_hits[:5]}")
    if mode == "enforce" and not ctj2_hits:
        violations.append("enforce mode requires CTJ2 protocol implementation in compiler/")
    return _result(
        "R11",
        "CT confinement",
        "I",
        "V2",
        mode,
        metrics={"ctj1_refs": len(ctj1_hits), "ctj2_refs": len(ctj2_hits)},
        limits={"ctj1_refs": limit, "min_ctj2_refs": 1 if mode == "enforce" else 0},
        violations=violations,
        has_baseline_debt=bool(ctj1_hits) or not bool(ctj2_hits),
    )


def _check_r12_runner_isolation(root: Path, mode: str) -> dict:
    kth1_hits = _scan_regex(root, ("compiler",), r"\bKTH1\b")
    pth_hits = _scan_regex(root, ("compiler",), r"\bPersistentTestHost\b")
    kth1_limit = 0 if mode == "enforce" else BASELINE_LIMITS["kth1_refs"]
    pth_limit = 0 if mode == "enforce" else BASELINE_LIMITS["persistent_test_host_refs"]
    violations = []
    if len(kth1_hits) > kth1_limit:
        violations.append(f"KTH1 references {len(kth1_hits)} > {kth1_limit}: {kth1_hits[:5]}")
    if len(pth_hits) > pth_limit:
        violations.append(f"PersistentTestHost references {len(pth_hits)} > {pth_limit}: {pth_hits[:5]}")
    return _result(
        "R12",
        "Runner isolation",
        "J",
        "V3",
        mode,
        metrics={"kth1_refs": len(kth1_hits), "persistent_test_host_refs": len(pth_hits)},
        limits={"kth1_refs": kth1_limit, "persistent_test_host_refs": pth_limit},
        violations=violations,
        has_baseline_debt=bool(kth1_hits or pth_hits),
    )


def _check_r13_bootstrap_release(root: Path, mode: str) -> dict:
    legacy_flags = _scan_regex(
        root,
        ("compiler", "cmake", "scripts"),
        r"KEEL_BOOTSTRAP_REWRITE|KOVA_BOOTSTRAP_REWRITE|KEEL_ALLOW_LEGACY_BOOTSTRAP|KEEL_COMPAT_SEED",
        exclude_substrings=("check_v2_ratchets.py", "test_check_v2_ratchets.py"),
    )
    lock_path = root / "bootstrap.lock"
    lock_valid = False
    refs_20261224 = 0
    if lock_path.is_file():
        try:
            lock_text = lock_path.read_text(encoding="utf-8")
            refs_20261224 = len(re.findall(r"20261224", lock_text))
            lock_data = json.loads(lock_text)
            lock_valid = (
                isinstance(lock_data, dict)
                and lock_data.get("schema_version") == 1
                and isinstance(lock_data.get("stage0_version"), str)
                and isinstance(lock_data.get("artifacts"), dict)
                and len(lock_data["artifacts"]) == 4
            )
        except (OSError, json.JSONDecodeError):
            lock_valid = False
    nightly_yml = root / ".github/workflows/nightly.yml"
    has_checkpoint_mode = (
        nightly_yml.is_file()
        and "bootstrap_checkpoint:" in nightly_yml.read_text(encoding="utf-8", errors="replace")
    )
    flags_limit = 0 if mode == "enforce" else BASELINE_LIMITS["legacy_bootstrap_flags"]
    refs_limit = 0 if mode == "enforce" else BASELINE_LIMITS["bootstrap_20261224_refs"]
    violations = []
    if len(legacy_flags) > flags_limit:
        violations.append(f"legacy bootstrap flags {len(legacy_flags)} > {flags_limit}: {legacy_flags[:5]}")
    if refs_20261224 > refs_limit:
        violations.append(f"20261224 bootstrap references {refs_20261224} > {refs_limit}")
    if not lock_valid:
        violations.append("bootstrap.lock is missing or fails basic schema validation")
    if not has_checkpoint_mode:
        violations.append(".github/workflows/nightly.yml missing bootstrap_checkpoint input")
    return _result(
        "R13",
        "Bootstrap and release",
        "K/L",
        "V0",
        mode,
        metrics={
            "legacy_bootstrap_flags": len(legacy_flags),
            "bootstrap_20261224_refs": refs_20261224,
            "bootstrap_lock_valid": lock_valid,
            "nightly_checkpoint_mode": has_checkpoint_mode,
        },
        limits={
            "legacy_bootstrap_flags": flags_limit,
            "bootstrap_20261224_refs": refs_limit,
            "bootstrap_lock_valid": True,
            "nightly_checkpoint_mode": True,
        },
        violations=violations,
        has_baseline_debt=refs_20261224 > 0,
    )


@dataclass(frozen=True)
class RatchetSpec:
    ratchet_id: str
    checker: Callable[[Path, str], dict]


RATCHETS: tuple[RatchetSpec, ...] = (
    RatchetSpec("R01", _check_r01_module_boundaries),
    RatchetSpec("R02", _check_r02_root_monolith),
    RatchetSpec("R03", _check_r03_memory_hygiene),
    RatchetSpec("R04", _check_r04_immutable_publication),
    RatchetSpec("R05", _check_r05_request_lifecycle),
    RatchetSpec("R06", _check_r06_query_soundness),
    RatchetSpec("R07", _check_r07_indexed_metadata_cas),
    RatchetSpec("R08", _check_r08_pir_schema),
    RatchetSpec("R09", _check_r09_backend_boundaries),
    RatchetSpec("R10", _check_r10_proof_diagnostics),
    RatchetSpec("R11", _check_r11_ct_confinement),
    RatchetSpec("R12", _check_r12_runner_isolation),
    RatchetSpec("R13", _check_r13_bootstrap_release),
)


def run_ratchets(
    root: Path,
    mode: str = "baseline",
    only: set[str] | None = None,
) -> dict:
    if mode not in ("baseline", "enforce"):
        raise ValueError(f"invalid mode: {mode!r}")
    selected = [spec for spec in RATCHETS if only is None or spec.ratchet_id in only]
    results = [spec.checker(root, mode) for spec in selected]
    failed = sum(1 for item in results if not item["passed"])
    baseline_debt = sum(1 for item in results if item["status"] == "baseline")
    passed_clean = sum(1 for item in results if item["status"] == "pass")
    return {
        "schema_version": 1,
        "mode": mode,
        "root": str(root.resolve()),
        "passed": failed == 0,
        "summary": {
            "total": len(results),
            "passed": len(results) - failed,
            "passed_clean": passed_clean,
            "baseline_debt": baseline_debt,
            "failed": failed,
        },
        "ratchets": results,
    }


def _render_text(report: dict) -> str:
    lines = [
        f"Kova v2 ratchets (mode={report['mode']}): "
        f"{report['summary']['passed']}/{report['summary']['total']} passed "
        f"(clean={report['summary']['passed_clean']}, "
        f"baseline_debt={report['summary']['baseline_debt']}, "
        f"failed={report['summary']['failed']})"
    ]
    for item in report["ratchets"]:
        tag = item["status"].upper()
        lines.append(f"  [{tag:8s}] {item['id']} {item['name']} (owner {item['owner']}, starts {item['starts']})")
        for violation in item["violations"]:
            lines.append(f"             - {violation}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root to check")
    parser.add_argument("--mode", choices=("baseline", "enforce"), default="baseline")
    parser.add_argument("--json", action="store_true", help="emit JSON report to stdout")
    parser.add_argument("--output", type=Path, help="optional path to write JSON report")
    parser.add_argument("--only", help="comma-separated ratchet IDs (e.g. R02,R07,R11)")
    args = parser.parse_args(argv)

    only = None
    if args.only:
        only = {part.strip().upper() for part in args.only.split(",") if part.strip()}
        valid = {spec.ratchet_id for spec in RATCHETS}
        unknown = sorted(only - valid)
        if unknown:
            parser.error(f"unknown ratchet ID(s): {', '.join(unknown)}")

    report = run_ratchets(args.root, mode=args.mode, only=only)
    encoded = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    if args.json:
        sys.stdout.write(encoded)
    else:
        print(_render_text(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
