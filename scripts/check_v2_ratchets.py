#!/usr/bin/env python3
"""Check the 13 Kova 0.5.3 Compiler v2 architectural ratchets (SDD-06 §11).

Supports two modes:
  - baseline: runs real V0 audit scripts, enforces documented non-increasing
              ceilings (SDD-06 §10.2: 228 root .kova files / 216,212 LOC unless
              compared against an explicit --base-ref git tree), and surfaces
              pre-existing debt accurately.
  - enforce:  fails closed on any audit failure, retired marker, missing
              semantic contract, invalid bootstrap lock, or missing/stale
              verified JSON gate receipt under --receipts-dir.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# SDD-06 §10.2 baseline ceilings.
# Ratchets are strictly non-increasing; never raise these silently.
BASELINE_LIMITS = {
    "root_kova_files": 228,
    "root_kova_loc": 216212,
    "non_host_raw_host_close": 21,
    "pkg_exports_merge_from": 11,
    "kqex_v15": 1,
    "bmeta_json": 2,
    "ctj1_refs": 3,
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
C_STYLE_SUFFIXES = frozenset({".kova", ".c", ".h", ".cpp"})
HASH_COMMENT_SUFFIXES = frozenset({".py", ".sh", ".cmake"})


@dataclass(frozen=True)
class RatchetContext:
    root: Path
    mode: str
    base_ref: str | None = None
    receipts_dir: Path | None = None
    head_sha: str | None = None


_C_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|//[^\n]*|/\*[\s\S]*?\*/'
)
_HASH_COMMENT_OR_STRING_RE = re.compile(
    r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|#[^\n]*'
)


def _strip_comments(text: str, suffix: str) -> str:
    """Strip line and block comments while preserving quoted string literals."""
    if suffix in HASH_COMMENT_SUFFIXES:
        return _HASH_COMMENT_OR_STRING_RE.sub(lambda m: m.group(1) or "", text)
    if suffix in C_STYLE_SUFFIXES:
        return _C_COMMENT_OR_STRING_RE.sub(
            lambda m: m.group(1) if m.group(1) is not None else ("\n" * m.group(0).count("\n")),
            text,
        )
    return text


_STRIPPED_CACHE: dict[tuple[Path, str], list[str]] = {}


def _load_cleaned_lines(root: Path, subdirs: tuple[str, ...], exclude_substrings: tuple[str, ...] = ()) -> list[tuple[str, list[str]]]:
    entries: list[tuple[str, list[str]]] = []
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
            key = (path, path.suffix)
            lines = _STRIPPED_CACHE.get(key)
            if lines is None:
                try:
                    raw = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lines = _strip_comments(raw, path.suffix).splitlines()
                _STRIPPED_CACHE[key] = lines
            entries.append((rel, lines))
    return entries


def _scan_regex(
    root: Path,
    subdirs: tuple[str, ...],
    pattern: str,
    *,
    exclude_substrings: tuple[str, ...] = (),
    exclude_fn_blocks: tuple[str, ...] = (),
) -> list[str]:
    rx = re.compile(pattern)
    hits: list[str] = []
    for rel, lines in _load_cleaned_lines(root, subdirs, exclude_substrings):
        in_excluded_fn = False
        for lineno, line in enumerate(lines, 1):
            if exclude_fn_blocks:
                if any(marker in line for marker in exclude_fn_blocks):
                    in_excluded_fn = True
                elif in_excluded_fn and line.startswith("}"):
                    in_excluded_fn = False
                    continue
                if in_excluded_fn:
                    continue
            if rx.search(line):
                hits.append(f"{rel}:{lineno}")
    return hits


def _run_python_script(script_path: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script_path), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
    )


SHA_RE = re.compile(r"[0-9a-f]{40}\Z")


def _resolve_repo_head_sha(root: Path) -> str | None:
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return sha if SHA_RE.fullmatch(sha) else None


def _check_receipt(
    ctx: RatchetContext,
    filename: str,
    *,
    required_in_enforce: bool = True,
) -> tuple[bool, list[str], dict]:
    if ctx.receipts_dir is None:
        if ctx.mode == "enforce" and required_in_enforce:
            return False, [f"missing --receipts-dir for required receipt {filename}"], {"receipt_present": False}
        return True, [], {"receipt_present": False}
    receipt_path = ctx.receipts_dir / filename
    if not receipt_path.is_file():
        if ctx.mode == "enforce" and required_in_enforce:
            return False, [f"missing required gate receipt: {receipt_path}"], {"receipt_present": False}
        return True, [], {"receipt_present": False}
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return False, [f"invalid receipt {filename}: {error}"], {"receipt_present": True, "receipt_valid": False}
    if not isinstance(data, dict):
        return False, [f"receipt {filename} must be a JSON object"], {"receipt_present": True, "receipt_valid": False}

    # Resolve repository HEAD independently and fail closed in enforce mode even if --head-sha is supplied.
    repo_head = _resolve_repo_head_sha(ctx.root)
    if ctx.mode == "enforce" and not repo_head:
        return (
            False,
            [f"cannot resolve repository HEAD SHA to verify receipt {filename}"],
            {"receipt_present": True, "receipt_valid": False},
        )
    if ctx.head_sha is not None:
        if not SHA_RE.fullmatch(ctx.head_sha):
            return False, [f"invalid --head-sha {ctx.head_sha!r}"], {"receipt_present": True, "receipt_valid": False}
        if repo_head is not None and ctx.head_sha != repo_head:
            return (
                False,
                [f"--head-sha {ctx.head_sha!r} does not match repository HEAD {repo_head!r}"],
                {"receipt_present": True, "receipt_valid": False},
            )
    expected_sha = repo_head or ctx.head_sha
    receipt_sha = data.get("head_sha")
    if expected_sha and receipt_sha != expected_sha:
        return (
            False,
            [f"receipt {filename} head_sha {receipt_sha!r} != expected {expected_sha!r}"],
            {"receipt_present": True, "receipt_valid": False},
        )

    errors: list[str] = []
    if data.get("passed") is not True:
        errors.append("passed must be true")
    if data.get("verdict") != "PASS":
        errors.append("verdict must be 'PASS'")
    command = data.get("command")
    if not isinstance(command, str) or not command.strip():
        errors.append("command must be a non-empty string")
    exit_code = data.get("exit_code")
    if type(exit_code) is not int or exit_code != 0:
        errors.append("exit_code must be integer 0")
    passed_tests = data.get("passed_tests")
    if type(passed_tests) is not int or passed_tests <= 0:
        errors.append("passed_tests must be a positive integer")
    if errors:
        return (
            False,
            [f"receipt {filename} lacks required evidence ({'; '.join(errors)})"],
            {"receipt_present": True, "receipt_valid": False},
        )
    return True, [], {"receipt_present": True, "receipt_valid": True, "receipt_head_sha": receipt_sha}


def _git_root_kova_counts(root: Path, base_ref: str) -> tuple[int, int]:
    listing = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "--name-only", base_ref, "compiler/"],
        text=True,
    )
    rel_paths = [
        line.strip()
        for line in listing.splitlines()
        if line.strip().endswith(".kova")
    ]
    total_loc = 0
    for rel in rel_paths:
        blob = subprocess.check_output(
            ["git", "-C", str(root), "show", f"{base_ref}:{rel}"],
            stderr=subprocess.DEVNULL,
        )
        total_loc += blob.count(b"\n")
    return len(rel_paths), total_loc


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


def _check_r01_module_boundaries(ctx: RatchetContext) -> dict:
    violations: list[str] = []
    audit_script = ctx.root / "scripts/audit_stage1_boundaries.py"
    audit_ok = False
    if audit_script.is_file():
        proc = _run_python_script(audit_script, ["--root", str(ctx.root), "--json"], ctx.root)
        audit_ok = proc.returncode == 0
        if not audit_ok:
            detail = (proc.stderr or proc.stdout).strip().splitlines()[:3]
            violations.append(f"audit_stage1_boundaries.py failed (exit {proc.returncode}): {detail}")
    elif ctx.mode == "enforce":
        violations.append("missing scripts/audit_stage1_boundaries.py")

    forbidden_imports = _scan_regex(
        ctx.root, ("compiler",), r"^\s*(?:pub\s+)?(?:lazy\s+)?import\s+core(?:\.|\b)"
    )
    stage1_direct_llvm = _scan_regex(
        ctx.root,
        ("compiler/direct_common", "compiler/direct_aarch64", "compiler/direct_x86_64"),
        r"^\s*(?:pub\s+)?import\s+.*(?:llvm_bridge|llvm_lower)",
    )
    if forbidden_imports:
        violations.append(f"retired core imports found: {forbidden_imports[:5]}")
    if stage1_direct_llvm:
        violations.append(f"direct backend imports LLVM modules: {stage1_direct_llvm[:5]}")
    return _result(
        "R01",
        "Module boundaries",
        "A",
        "V0",
        ctx.mode,
        metrics={
            "audit_script_present": audit_script.is_file(),
            "audit_stage1_boundaries_passed": audit_ok if audit_script.is_file() else None,
            "retired_core_imports": len(forbidden_imports),
            "direct_backend_llvm_imports": len(stage1_direct_llvm),
        },
        limits={"retired_core_imports": 0, "direct_backend_llvm_imports": 0, "audit_passed": True},
        violations=violations,
        has_baseline_debt=not audit_script.is_file(),
    )


def _check_r02_root_monolith(ctx: RatchetContext) -> dict:
    compiler_dir = ctx.root / "compiler"
    files = sorted(compiler_dir.glob("*.kova")) if compiler_dir.is_dir() else []
    file_count = len(files)
    loc = sum(p.read_text(encoding="utf-8", errors="replace").count("\n") for p in files)
    fixed_files = BASELINE_LIMITS["root_kova_files"]
    fixed_loc = BASELINE_LIMITS["root_kova_loc"]
    violations: list[str] = []
    source = "sdd-06-10.2"
    base_files = None
    base_loc = None
    over_fixed_ceiling = file_count > fixed_files or loc > fixed_loc
    if ctx.base_ref:
        try:
            base_files, base_loc = _git_root_kova_counts(ctx.root, ctx.base_ref)
            source = f"sdd-06-10.2+git:{ctx.base_ref}"
        except (OSError, subprocess.SubprocessError) as error:
            violations.append(f"failed to read --base-ref {ctx.base_ref!r}: {error}")
    if base_files is not None and base_loc is not None:
        if ctx.mode == "enforce":
            max_files = min(fixed_files, base_files)
            max_loc = min(fixed_loc, base_loc)
        else:
            max_files = base_files
            max_loc = base_loc
    else:
        max_files = fixed_files
        max_loc = fixed_loc
    if file_count > max_files:
        violations.append(f"root compiler .kova files {file_count} > limit {max_files} ({source})")
    if loc > max_loc:
        violations.append(f"root compiler .kova LOC {loc} > limit {max_loc} ({source})")
    return _result(
        "R02",
        "Root monolith",
        "A/L",
        "V0",
        ctx.mode,
        metrics={
            "root_kova_files": file_count,
            "root_kova_loc": loc,
            "fixed_max_files": fixed_files,
            "fixed_max_loc": fixed_loc,
            "base_ref_files": base_files,
            "base_ref_loc": base_loc,
            "over_fixed_ceiling": over_fixed_ceiling,
            "limit_source": source,
        },
        limits={"max_root_kova_files": max_files, "max_root_kova_loc": max_loc},
        violations=violations,
        has_baseline_debt=file_count > 0 or over_fixed_ceiling,
    )


def _check_r03_memory_hygiene(ctx: RatchetContext) -> dict:
    violations: list[str] = []
    hygiene_script = ctx.root / "scripts/check_compiler_mem_hygiene.py"
    metrics: dict = {"hygiene_script_present": hygiene_script.is_file()}
    has_debt = False
    if hygiene_script.is_file() and (ctx.root / "compiler").is_dir():
        proc = _run_python_script(
            hygiene_script,
            ["--compiler-dir", str(ctx.root / "compiler")],
            ctx.root,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        metrics["hygiene_exit_code"] = proc.returncode
        summary_match = re.search(
            r"compiler memory hygiene:\s*DomainBytes\.try_with_capacity=(\d+)/(\d+),\s*"
            r"DomainVec_owned_escape=(\d+)/(\d+),\s*ArenaMgr\.unbounded=(\d+)/(\d+),\s*"
            r"Domain_destroy=(\d+)/(\d+),\s*driver_raw_host_close=(\d+)/(\d+),\s*"
            r"non_host_raw_host_close=(\d+)/(\d+)",
            output,
        )
        if summary_match:
            vals = [int(x) for x in summary_match.groups()]
            metrics.update(
                {
                    "domain_bytes_try_with_capacity": vals[0],
                    "domain_vec_owned_escape": vals[2],
                    "arena_mgr_unbounded": vals[4],
                    "domain_destroy": vals[6],
                    "driver_raw_host_close": vals[8],
                    "non_host_raw_host_close": vals[10],
                }
            )
            if ctx.mode == "enforce":
                if proc.returncode != 0:
                    violations.append(f"check_compiler_mem_hygiene.py failed (exit {proc.returncode}): {summary_match.group(0)}")
            else:
                zero_checks = [
                    ("DomainBytes.try_with_capacity", vals[0], vals[1]),
                    ("DomainVec_owned_escape", vals[2], vals[3]),
                    ("ArenaMgr.unbounded", vals[4], vals[5]),
                    ("Domain_destroy", vals[6], vals[7]),
                    ("driver_raw_host_close", vals[8], vals[9]),
                ]
                for label, actual, limit in zero_checks:
                    if actual > limit:
                        violations.append(f"{label} {actual} > {limit}")
                if vals[10] > BASELINE_LIMITS["non_host_raw_host_close"]:
                    violations.append(
                        f"non_host_raw_host_close {vals[10]} > baseline {BASELINE_LIMITS['non_host_raw_host_close']}"
                    )
                elif vals[10] > vals[11]:
                    has_debt = True
        elif proc.returncode != 0:
            violations.append(f"check_compiler_mem_hygiene.py failed (exit {proc.returncode})")
    elif ctx.mode == "enforce":
        violations.append("missing scripts/check_compiler_mem_hygiene.py")

    unbounded_calls = _scan_regex(
        ctx.root,
        ("compiler",),
        r"\bArenaMgr\.unbounded\s*\(",
        exclude_substrings=("storage/region.kova", "kova_hir_borrow.kova", "diagnostics/registry.kova"),
    )
    host_setenv = _scan_regex(ctx.root, ("compiler",), r"\bhost_setenv\s*\(")
    metrics["direct_arena_unbounded_calls"] = len(unbounded_calls)
    metrics["host_setenv_calls"] = len(host_setenv)
    if unbounded_calls:
        violations.append(f"ArenaMgr.unbounded() call sites found: {unbounded_calls[:5]}")
    if host_setenv:
        violations.append(f"forbidden host_setenv calls in compiler/: {host_setenv[:5]}")
    return _result(
        "R03",
        "Memory hygiene",
        "B",
        "V0",
        ctx.mode,
        metrics=metrics,
        limits={
            "direct_arena_unbounded_calls": 0,
            "host_setenv_calls": 0,
            "non_host_raw_host_close": 20 if ctx.mode == "enforce" else BASELINE_LIMITS["non_host_raw_host_close"],
        },
        violations=violations,
        has_baseline_debt=has_debt,
    )


def _check_r04_immutable_publication(ctx: RatchetContext) -> dict:
    emit_kir = _scan_regex(ctx.root, ("compiler",), r'"--emit-kir"')
    _, r_violations, r_metrics = _check_receipt(ctx, "r04_immutable_publication.json")
    violations = list(r_violations)
    if emit_kir:
        violations.append(f"retired --emit-kir flag referenced in compiler/: {emit_kir[:5]}")
    return _result(
        "R04",
        "Immutable publication",
        "B/C",
        "V1",
        ctx.mode,
        metrics={"retired_emit_kir_refs": len(emit_kir), **r_metrics},
        limits={"retired_emit_kir_refs": 0, "receipt_required": ctx.mode == "enforce"},
        violations=violations,
    )


def _check_r05_request_lifecycle(ctx: RatchetContext) -> dict:
    session_files = [
        "compiler/daemon_session.kova",
        "compiler/daemon_scheduler.kova",
        "compiler/daemon_worker.kova",
    ]
    missing = [rel for rel in session_files if not (ctx.root / rel).is_file()]
    _, r_violations, r_metrics = _check_receipt(ctx, "r05_request_lifecycle.json")
    violations = list(r_violations)
    if ctx.mode == "enforce" and missing:
        violations.append(f"missing daemon lifecycle modules: {missing}")
    return _result(
        "R05",
        "Request lifecycle",
        "A",
        "V1",
        ctx.mode,
        metrics={"present_modules": len(session_files) - len(missing), "missing_modules": missing, **r_metrics},
        limits={"missing_modules": 0 if ctx.mode == "enforce" else len(session_files), "receipt_required": ctx.mode == "enforce"},
        violations=violations,
        has_baseline_debt=bool(missing),
    )


def _check_r06_query_soundness(ctx: RatchetContext) -> dict:
    proj_re = re.compile(r"\b(" + "|".join(re.escape(p) for p in SEMANTIC_PROJECTIONS) + r")\b")
    found_set: set[str] = set()
    for _, lines in _load_cleaned_lines(ctx.root, ("compiler",)):
        for line in lines:
            for match in proj_re.findall(line):
                found_set.add(match)
        if len(found_set) == len(SEMANTIC_PROJECTIONS):
            break
    missing = [p for p in SEMANTIC_PROJECTIONS if p not in found_set]
    _, r_violations, r_metrics = _check_receipt(ctx, "r06_query_soundness.json")
    violations = list(r_violations)
    if ctx.mode == "enforce" and missing:
        violations.append(f"missing semantic projection digests (comment-stripped): {missing}")
    return _result(
        "R06",
        "Query soundness",
        "C/E",
        "V2",
        ctx.mode,
        metrics={"projections_present": len(found_set), "projections_total": len(SEMANTIC_PROJECTIONS), **r_metrics},
        limits={
            "min_projections_present": len(SEMANTIC_PROJECTIONS) if ctx.mode == "enforce" else 0,
            "receipt_required": ctx.mode == "enforce",
        },
        violations=violations,
        has_baseline_debt=bool(missing),
    )


def _check_r07_indexed_metadata_cas(ctx: RatchetContext) -> dict:
    # Scope strictly to transitive PkgExports merging (not unrelated `.merge_from(` calls
    # or the single-package local clone helper `query_clone_pkg_exports`).
    merge_hits = _scan_regex(
        ctx.root,
        ("compiler",),
        r"(?:\bPkgExports\.merge_from\b|\bmerge_exports\s*\(|\b(?:merged|merged_deps|merged_exports|u_merged|exports|pkg_exports|dep_exports)\.merge_from\s*\()",
        exclude_fn_blocks=("pub fn query_clone_pkg_exports",),
    )
    kqex_hits = _scan_regex(ctx.root, ("compiler",), r"KQEX[^\n]{0,16}(?:15|v15)")
    bmeta_json_hits = _scan_regex(ctx.root, ("compiler",), r"\.bmeta\b[^\n]*json|json[^\n]*\.bmeta\b")
    _, r_violations, r_metrics = _check_receipt(ctx, "r07_indexed_metadata.json")

    limits = {
        "pkg_exports_merge_from": 0 if ctx.mode == "enforce" else BASELINE_LIMITS["pkg_exports_merge_from"],
        "kqex_v15": 0 if ctx.mode == "enforce" else BASELINE_LIMITS["kqex_v15"],
        "bmeta_json": 0 if ctx.mode == "enforce" else BASELINE_LIMITS["bmeta_json"],
        "receipt_required": ctx.mode == "enforce",
    }
    violations = list(r_violations)
    if len(merge_hits) > limits["pkg_exports_merge_from"]:
        violations.append(
            f"transitive PkgExports.merge_from count {len(merge_hits)} > {limits['pkg_exports_merge_from']}: {merge_hits[:5]}"
        )
    if len(kqex_hits) > limits["kqex_v15"]:
        violations.append(f"KQEX v15 count {len(kqex_hits)} > {limits['kqex_v15']}: {kqex_hits[:5]}")
    if len(bmeta_json_hits) > limits["bmeta_json"]:
        violations.append(f"JSON .bmeta count {len(bmeta_json_hits)} > {limits['bmeta_json']}: {bmeta_json_hits[:5]}")
    return _result(
        "R07",
        "Indexed metadata and CAS",
        "C",
        "V2",
        ctx.mode,
        metrics={
            "pkg_exports_merge_from": len(merge_hits),
            "kqex_v15": len(kqex_hits),
            "bmeta_json": len(bmeta_json_hits),
            **r_metrics,
        },
        limits=limits,
        violations=violations,
        has_baseline_debt=bool(merge_hits or kqex_hits or bmeta_json_hits),
    )


def _check_r08_pir_schema(ctx: RatchetContext) -> dict:
    compat_hits = _scan_regex(
        ctx.root,
        ("compiler", "scripts"),
        r"\bCBPIR_MOD_CLEANUP_PUSH_COMPAT\b",
        exclude_substrings=("check_arch_ratchet.py", "check_v2_ratchets.py"),
    )
    _, r_violations, r_metrics = _check_receipt(ctx, "r08_pir_schema.json")
    violations = list(r_violations)
    if compat_hits:
        violations.append(f"retired CBPIR_MOD_CLEANUP_PUSH_COMPAT found: {compat_hits[:5]}")
    return _result(
        "R08",
        "PIR and schema",
        "G",
        "V2",
        ctx.mode,
        metrics={"retired_cbpir_compat_refs": len(compat_hits), **r_metrics},
        limits={"retired_cbpir_compat_refs": 0, "receipt_required": ctx.mode == "enforce"},
        violations=violations,
    )


def _check_r09_backend_boundaries(ctx: RatchetContext) -> dict:
    violations: list[str] = []
    isa_script = ctx.root / "scripts/audit_isa_boundaries.py"
    isa_ok = False
    if isa_script.is_file():
        proc = _run_python_script(isa_script, ["--root", str(ctx.root), "--json"], ctx.root)
        isa_ok = proc.returncode == 0
        if not isa_ok:
            detail = (proc.stderr or proc.stdout).strip().splitlines()[:3]
            violations.append(f"audit_isa_boundaries.py failed (exit {proc.returncode}): {detail}")
    elif ctx.mode == "enforce":
        violations.append("missing scripts/audit_isa_boundaries.py")

    direct_target_machine = _scan_regex(
        ctx.root,
        ("compiler/direct_common", "compiler/direct_aarch64", "compiler/direct_x86_64"),
        r"\b(?:LLVMCreateTargetMachine|create_target_machine|TargetMachine\s*[.(])",
    )
    exec_mem_imports = _scan_regex(
        ctx.root,
        ("compiler",),
        r"^\s*(?:pub\s+)?import\s+.*exec_mem",
        exclude_substrings=("ct_jit/worker/",),
    )
    exec_mmap_stage1 = _scan_regex(
        ctx.root,
        ("compiler",),
        r"\b(?:PROT_EXEC|PAGE_EXECUTE|PAGE_EXECUTE_READWRITE|MAP_JIT)\b",
        exclude_substrings=("ct_jit/worker/",),
    )
    limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["exec_mem_stage1_imports"]
    if direct_target_machine:
        violations.append(f"LLVM TargetMachine usage in Direct backend: {direct_target_machine[:5]}")
    if len(exec_mem_imports) > limit:
        violations.append(f"Stage-1 exec_mem imports {len(exec_mem_imports)} > {limit}: {exec_mem_imports[:5]}")
    if exec_mmap_stage1:
        violations.append(f"Stage-1 executable memory flags found: {exec_mmap_stage1[:5]}")
    return _result(
        "R09",
        "Backend boundaries",
        "H",
        "V0",
        ctx.mode,
        metrics={
            "audit_isa_boundaries_present": isa_script.is_file(),
            "audit_isa_boundaries_passed": isa_ok if isa_script.is_file() else None,
            "direct_target_machine_refs": len(direct_target_machine),
            "exec_mem_stage1_imports": len(exec_mem_imports),
            "exec_mmap_stage1_flags": len(exec_mmap_stage1),
        },
        limits={
            "audit_isa_passed": True,
            "direct_target_machine_refs": 0,
            "exec_mem_stage1_imports": limit,
            "exec_mmap_stage1_flags": 0,
        },
        violations=violations,
        has_baseline_debt=not isa_script.is_file(),
    )


def _check_r10_proof_diagnostics(ctx: RatchetContext) -> dict:
    violations: list[str] = []
    diag_script = ctx.root / "scripts/check_diagnostic_registry.py"
    diag_ok = None
    if diag_script.is_file() and (ctx.root / "compiler/diagnostics/registry.kova").is_file():
        proc = _run_python_script(diag_script, [], ctx.root)
        diag_ok = proc.returncode == 0
        if not diag_ok:
            detail = (proc.stderr or proc.stdout).strip().splitlines()[:3]
            violations.append(f"check_diagnostic_registry.py failed (exit {proc.returncode}): {detail}")
    elif ctx.mode == "enforce":
        violations.append("missing scripts/check_diagnostic_registry.py or compiler/diagnostics/registry.kova")
    _, r_violations, r_metrics = _check_receipt(ctx, "r10_proof_diagnostics.json")
    violations.extend(r_violations)
    return _result(
        "R10",
        "Proof and diagnostics",
        "F/D",
        "V2",
        ctx.mode,
        metrics={"diagnostic_registry_check_passed": diag_ok, **r_metrics},
        limits={"diagnostic_registry_check_passed": True, "receipt_required": ctx.mode == "enforce"},
        violations=violations,
        has_baseline_debt=diag_ok is None,
    )


def _check_r11_ct_confinement(ctx: RatchetContext) -> dict:
    ctj1_hits = _scan_regex(ctx.root, ("compiler",), r"\bCTJ1\b")
    ctj2_hits = _scan_regex(ctx.root, ("compiler",), r"\bCTJ2\b")
    _, r_violations, r_metrics = _check_receipt(ctx, "r11_ct_confinement.json")
    limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["ctj1_refs"]
    violations = list(r_violations)
    if len(ctj1_hits) > limit:
        violations.append(f"CTJ1 references {len(ctj1_hits)} > {limit}: {ctj1_hits[:5]}")
    if ctx.mode == "enforce" and not ctj2_hits:
        violations.append("enforce mode requires CTJ2 protocol implementation (comment-stripped) in compiler/")
    return _result(
        "R11",
        "CT confinement",
        "I",
        "V2",
        ctx.mode,
        metrics={"ctj1_refs": len(ctj1_hits), "ctj2_refs": len(ctj2_hits), **r_metrics},
        limits={"ctj1_refs": limit, "min_ctj2_refs": 1 if ctx.mode == "enforce" else 0, "receipt_required": ctx.mode == "enforce"},
        violations=violations,
        has_baseline_debt=bool(ctj1_hits) or not bool(ctj2_hits),
    )


def _check_r12_runner_isolation(ctx: RatchetContext) -> dict:
    kth1_hits = _scan_regex(ctx.root, ("compiler",), r"\bKTH1\b")
    pth_hits = _scan_regex(ctx.root, ("compiler",), r"\bPersistentTestHost\b")
    _, r_violations, r_metrics = _check_receipt(ctx, "r12_runner_isolation.json")
    kth1_limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["kth1_refs"]
    pth_limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["persistent_test_host_refs"]
    violations = list(r_violations)
    if len(kth1_hits) > kth1_limit:
        violations.append(f"KTH1 references {len(kth1_hits)} > {kth1_limit}: {kth1_hits[:5]}")
    if len(pth_hits) > pth_limit:
        violations.append(f"PersistentTestHost references {len(pth_hits)} > {pth_limit}: {pth_hits[:5]}")
    return _result(
        "R12",
        "Runner isolation",
        "J",
        "V3",
        ctx.mode,
        metrics={"kth1_refs": len(kth1_hits), "persistent_test_host_refs": len(pth_hits), **r_metrics},
        limits={"kth1_refs": kth1_limit, "persistent_test_host_refs": pth_limit, "receipt_required": ctx.mode == "enforce"},
        violations=violations,
        has_baseline_debt=bool(kth1_hits or pth_hits),
    )


def _check_r13_bootstrap_release(ctx: RatchetContext) -> dict:
    from scripts import bootstrap_lock

    legacy_flags = _scan_regex(
        ctx.root,
        ("compiler", "cmake", "scripts"),
        r"KEEL_BOOTSTRAP_REWRITE|KOVA_BOOTSTRAP_REWRITE|KEEL_ALLOW_LEGACY_BOOTSTRAP|KEEL_COMPAT_SEED",
        exclude_substrings=("check_v2_ratchets.py", "test_check_v2_ratchets.py"),
    )
    lock_path = ctx.root / "bootstrap.lock"
    lock_valid = False
    refs_20261224 = 0
    stage0_version = ""
    violations: list[str] = []
    if lock_path.is_file():
        try:
            lock_text = lock_path.read_text(encoding="utf-8")
            refs_20261224 = len(re.findall(r"20261224", lock_text))
            lock_data = json.loads(lock_text)
            bootstrap_lock.validate_lock(lock_data)
            lock_valid = True
            stage0_version = str(lock_data.get("stage0_version", ""))
        except (OSError, json.JSONDecodeError, bootstrap_lock.BootstrapError) as error:
            violations.append(f"bootstrap_lock.validate_lock failed: {error}")
    else:
        violations.append("missing bootstrap.lock")

    nightly_yml = ctx.root / ".github/workflows/nightly.yml"
    nightly_text = nightly_yml.read_text(encoding="utf-8", errors="replace") if nightly_yml.is_file() else ""
    has_checkpoint_mode = "bootstrap_checkpoint:" in nightly_text and "expected_sha:" in nightly_text
    if not has_checkpoint_mode:
        violations.append(".github/workflows/nightly.yml missing bootstrap_checkpoint/expected_sha inputs")

    flags_limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["legacy_bootstrap_flags"]
    refs_limit = 0 if ctx.mode == "enforce" else BASELINE_LIMITS["bootstrap_20261224_refs"]
    if len(legacy_flags) > flags_limit:
        violations.append(f"legacy bootstrap flags {len(legacy_flags)} > {flags_limit}: {legacy_flags[:5]}")
    if refs_20261224 > refs_limit:
        violations.append(f"20261224 bootstrap references {refs_20261224} > {refs_limit}")
    _, r_violations, r_metrics = _check_receipt(ctx, "r13_release_qualification.json")
    violations.extend(r_violations)
    return _result(
        "R13",
        "Bootstrap and release",
        "K/L",
        "V0",
        ctx.mode,
        metrics={
            "legacy_bootstrap_flags": len(legacy_flags),
            "bootstrap_20261224_refs": refs_20261224,
            "stage0_version": stage0_version,
            "bootstrap_lock_valid": lock_valid,
            "nightly_checkpoint_mode": has_checkpoint_mode,
            **r_metrics,
        },
        limits={
            "legacy_bootstrap_flags": flags_limit,
            "bootstrap_20261224_refs": refs_limit,
            "bootstrap_lock_valid": True,
            "nightly_checkpoint_mode": True,
            "receipt_required": ctx.mode == "enforce",
        },
        violations=violations,
        has_baseline_debt=refs_20261224 > 0,
    )


@dataclass(frozen=True)
class RatchetSpec:
    ratchet_id: str
    checker: Callable[[RatchetContext], dict]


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
    *,
    base_ref: str | None = None,
    receipts_dir: Path | None = None,
    head_sha: str | None = None,
) -> dict:
    if mode not in ("baseline", "enforce"):
        raise ValueError(f"invalid mode: {mode!r}")
    _STRIPPED_CACHE.clear()
    ctx = RatchetContext(
        root=root,
        mode=mode,
        base_ref=base_ref,
        receipts_dir=receipts_dir,
        head_sha=head_sha,
    )
    selected = [spec for spec in RATCHETS if only is None or spec.ratchet_id in only]
    results = [spec.checker(ctx) for spec in selected]
    failed = sum(1 for item in results if not item["passed"])
    baseline_debt = sum(1 for item in results if item["status"] == "baseline")
    passed_clean = sum(1 for item in results if item["status"] == "pass")
    return {
        "schema_version": 1,
        "mode": mode,
        "root": str(root.resolve()),
        "base_ref": base_ref,
        "receipts_dir": str(receipts_dir.resolve()) if receipts_dir else None,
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
    parser.add_argument("--base-ref", help="optional git ref for R02 root monolith comparison")
    parser.add_argument("--receipts-dir", type=Path, help="directory containing verified JSON gate receipts")
    parser.add_argument("--head-sha", help="expected git commit SHA verified against receipts")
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

    report = run_ratchets(
        args.root,
        mode=args.mode,
        only=only,
        base_ref=args.base_ref,
        receipts_dir=args.receipts_dir,
        head_sha=args.head_sha,
    )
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
