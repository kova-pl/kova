#!/usr/bin/env python3
"""Deterministic generator and fail-closed verifier for Kova's self-hosted PCO
verified-facts bundle (`cmake/verified_facts/compiler_v2_verify_cores.facts.json`).

Runs `kova verify --emit-facts` across all pure formally verified compiler kernels
under `compiler/v2/verify_cores/*.kova`, validates Mode-A proof coverage and
source SHA-256 digests, and emits a canonical, source-hash-bound
`kova.verify.facts.v1` JSON artifact matching `compiler/pir/pco_verified_facts.kova`.

Modes:
  1. Generate (default):
       python3 scripts/gen_compiler_verified_facts.py --kova /path/to/kova
  2. Offline fail-closed verification (zero Z3 invocations, safe for CMake/CI):
       python3 scripts/gen_compiler_verified_facts.py --verify cmake/verified_facts/compiler_v2_verify_cores.facts.json
  3. Optimization evidence manifest verification (`kova.optimization-evidence.v1`):
       python3 scripts/gen_compiler_verified_facts.py --verify-evidence path/to/bin.kova.opt-evidence.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORES_REL = Path("compiler/v2/verify_cores")
DEFAULT_OUT_REL = Path("cmake/verified_facts/compiler_v2_verify_cores.facts.json")

PCO_SCHEMA_V1 = "kova.verify.facts.v1"
OPT_EVIDENCE_SCHEMA_V1 = "kova.optimization-evidence.v1"

SOUND_PROOF_MODES = frozenset({"exact", "inductive", "mode_a"})
VALID_FACT_KINDS = frozenset({
    "proved_in_bounds",
    "VERIFIED_INBOUNDS",
    "proved_no_overflow",
    "VERIFIED_NSW",
    "VERIFIED_NUW",
    "proved_is_some",
    "proved_nonnull",
    "VERIFIED_NONNULL",
    "proved_nonzero_div",
    "VERIFIED_NONZERO_DIV",
})
HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VC_HEADER_RE = re.compile(r"^;\s*kova verify VC:\s*(\S+::\S+)\s*$", re.MULTILINE)


class DuplicateKeyError(ValueError):
    """Raised when any JSON object contains duplicate keys (fail-closed Mode-B guard)."""


def strict_json_loads(raw: str) -> Any:
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for k, v in pairs:
            if k in obj:
                raise DuplicateKeyError(f"duplicate JSON key: {k!r}")
            obj[k] = v
        return obj

    return json.loads(raw, object_pairs_hook=_no_dups)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def canonical_json_text(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def normalize_rel_path(path_str: str, root: Path, fallback_rel: str) -> str:
    if not path_str:
        return fallback_rel
    p = Path(path_str)
    root_resolved = root.resolve()
    candidates = [p]
    try:
        candidates.append(p.resolve())
    except OSError:
        pass
    for cand in candidates:
        try:
            rel = cand.relative_to(root_resolved)
            return rel.as_posix()
        except ValueError:
            pass
        try:
            rel = cand.relative_to(root)
            return rel.as_posix()
        except ValueError:
            pass
    # If already a clean relative POSIX path under root, normalize slashes.
    if not p.is_absolute():
        norm = Path(path_str.replace("\\", "/")).as_posix()
        if not norm.startswith("../") and norm != "..":
            return norm
    return fallback_rel


def compute_source_root_sha256(entries: list[tuple[str, str]]) -> str:
    lines = [f"{digest}  {rel_path}\n" for rel_path, digest in sorted(entries, key=lambda item: item[0])]
    return sha256_bytes("".join(lines).encode("utf-8"))


def compute_bundle_digest(doc: dict[str, Any]) -> str:
    payload = {
        "functions": doc.get("functions"),
        "mode": doc.get("mode"),
        "mode_a_only": doc.get("mode_a_only"),
        "proof_coverage": doc.get("proof_coverage"),
        "schema": doc.get("schema"),
        "source_files": doc.get("source_files"),
        "source_root_sha256": doc.get("source_root_sha256"),
        "trusted_premise_count": doc.get("trusted_premise_count"),
        "verifier_version": doc.get("verifier_version"),
    }
    return sha256_bytes(canonical_json_bytes(payload))


def discover_kernel_files(cores_dir: Path, root: Path) -> list[tuple[Path, str]]:
    if not cores_dir.is_dir():
        raise RuntimeError(f"verify_cores directory does not exist: {cores_dir}")
    root_resolved = root.resolve()
    files = sorted(p.resolve() for p in cores_dir.glob("*.kova") if p.is_file())
    if not files:
        raise RuntimeError(f"no .kova kernel files found in {cores_dir}")
    result: list[tuple[Path, str]] = []
    for p in files:
        try:
            rel = p.relative_to(root_resolved).as_posix()
        except ValueError:
            rel = f"{DEFAULT_CORES_REL.as_posix()}/{p.name}"
        result.append((p, rel))
    return result


def resolve_kova_bin(explicit: str | None, root: Path) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]))
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]) / "kova")
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    candidates.extend([
        root / "build" / "kova",
        root / "build-mac-rel" / "kova",
        Path("/tmp/bld-053-final/kova"),
    ])
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise RuntimeError("unable to locate executable `kova` binary; pass --kova or set KOVA_BIN")


def resolve_z3_bin(explicit: str | None) -> str | None:
    if explicit:
        p = Path(explicit)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p.resolve())
        raise RuntimeError(f"--solver does not exist or is not executable: {explicit}")
    for env_key in ("Z3_BIN", "KOVA_Z3_BIN"):
        val = os.environ.get(env_key)
        if val and Path(val).is_file():
            return str(Path(val).resolve())
    return shutil.which("z3")


def make_clean_env(root: Path, cache_dir: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    source_root = root.resolve()
    std_dir = (source_root / "std") if (source_root / "std").is_dir() else (DEFAULT_ROOT / "std").resolve()
    env["KOVA_SOURCE_ROOT"] = str(source_root if (source_root / "std").is_dir() else DEFAULT_ROOT.resolve())
    env["KEEL_SOURCE_ROOT"] = env["KOVA_SOURCE_ROOT"]
    env["KOVA_STD_DIR"] = str(std_dir)
    env["KEEL_STD_DIR"] = str(std_dir)
    env["KOVA_CACHE_DIR"] = str(cache_dir.resolve())
    return env


def cross_verify_smt2_unresolved(
    kova: Path,
    z3_bin: str,
    kernel_path: Path,
    unresolved_ids: set[str],
    expected_total: int,
    env: dict[str, str],
    work_dir: Path,
    z3_timeout_s: int,
) -> int:
    """Cross-verify ONLY unresolved timeout/resource-limit VCs via direct Z3 on emitted .smt2."""
    smt_dir = (work_dir / f"smt_{kernel_path.stem}").resolve()
    smt_dir.mkdir(parents=True, exist_ok=True)
    emit = subprocess.run(
        [str(kova), "verify", "--emit-only", "--emit-smt2", str(smt_dir), str(kernel_path)],
        env=env,
        capture_output=True,
        text=True,
    )
    if emit.returncode != 0:
        raise RuntimeError(f"{kernel_path.name}: --emit-smt2 failed rc={emit.returncode}: {emit.stderr.strip()}")
    smt_files = sorted(smt_dir.glob("*.smt2"))
    if len(smt_files) != expected_total:
        raise RuntimeError(
            f"{kernel_path.name}: emitted {len(smt_files)} .smt2 files != expected total {expected_total}"
        )

    matched_ids: set[str] = set()
    proved_extra = 0
    for smt in smt_files:
        raw = smt.read_bytes()
        if not raw or b"\x00" in raw or raw.count(b"(") != raw.count(b")"):
            raise RuntimeError(f"{kernel_path.name}: corrupt .smt2 script {smt.name}")
        text = raw.decode("utf-8", errors="replace")
        m = VC_HEADER_RE.search(text)
        if not m:
            raise RuntimeError(f"{kernel_path.name}: missing VC header in {smt.name}")
        vc_id = m.group(1)
        if vc_id not in unresolved_ids:
            continue
        matched_ids.add(vc_id)
        zr = subprocess.run([z3_bin, f"-T:{z3_timeout_s}", str(smt)], capture_output=True, text=True)
        first = zr.stdout.strip().splitlines()[0] if zr.stdout.strip() else "EMPTY"
        expected = "sat" if "::premise_consistency" in vc_id else "unsat"
        if zr.returncode != 0 or first != expected:
            raise RuntimeError(
                f"{kernel_path.name}: direct Z3 failed on {vc_id} (rc={zr.returncode}, got={first!r}, expected={expected!r})"
            )
        proved_extra += 1

    missing = unresolved_ids - matched_ids
    if missing:
        raise RuntimeError(f"{kernel_path.name}: unresolved VCs missing from emitted .smt2: {sorted(missing)}")
    return proved_extra


def verify_single_kernel(
    kova: Path,
    z3_bin: str | None,
    root: Path,
    kernel_path: Path,
    rel_path: str,
    timeout_ms: int,
    z3_timeout_s: int,
    work_root: Path,
) -> dict[str, Any]:
    kdir = (work_root / kernel_path.stem).resolve()
    cache_dir = (kdir / "cache").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    facts_out = (kdir / f"{kernel_path.stem}.facts.json").resolve()
    env = make_clean_env(root, cache_dir)

    cmd = [
        str(kova),
        "verify",
        "--timeout-ms",
        str(timeout_ms),
        "--json",
        "--emit-facts",
        str(facts_out),
    ]
    if z3_bin:
        cmd.extend(["--solver", z3_bin])
    cmd.append(str(kernel_path))

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    stdout = proc.stdout.strip()
    if not stdout.startswith("{"):
        raise RuntimeError(
            f"{rel_path}: kova verify did not emit JSON (rc={proc.returncode}): {proc.stderr.strip() or stdout[:300]}"
        )
    report = strict_json_loads(stdout)
    summary = report.get("summary")
    if not isinstance(summary, dict):
        raise RuntimeError(f"{rel_path}: missing summary in kova verify JSON")

    functions_checked = int(summary.get("functions", 0))
    goals_total = int(summary.get("goals_total", 0))
    goals_proved = int(summary.get("goals_proved", 0))
    goals_failed = int(summary.get("goals_failed", 0))
    goals_timeout = int(summary.get("goals_timeout", 0))
    goals_unknown = int(summary.get("goals_unknown", 0))
    goals_unsupported = int(summary.get("goals_unsupported", 0))
    goals_infra = int(summary.get("goals_infra_error", 0))
    skipped = int(summary.get("skipped_targets", 0))
    trusted = int(summary.get("trusted_premise_count", 0))
    assumes = int(summary.get("builtin_assume_count", 0))

    if goals_total <= 0:
        raise RuntimeError(f"{rel_path}: expected goals_total > 0, got {goals_total}")
    if any(v != 0 for v in (goals_failed, goals_unknown, goals_unsupported, skipped, trusted, assumes)):
        raise RuntimeError(
            f"{rel_path}: soundness/coverage failure: failed={goals_failed} unknown={goals_unknown} "
            f"unsupported={goals_unsupported} skipped={skipped} trusted={trusted} assume={assumes}"
        )

    verdict = str(report.get("verdict", ""))
    goals_proved_total = goals_proved
    z3_cross_verified = 0

    if verdict == "PROVED" and proc.returncode == 0 and goals_proved == goals_total and goals_timeout == 0 and goals_infra == 0:
        effective_verdict = "PROVED"
    else:
        if goals_proved + goals_timeout + goals_infra != goals_total:
            raise RuntimeError(
                f"{rel_path}: unexpected verdict={verdict} rc={proc.returncode} summary={summary}"
            )
        unresolved: set[str] = set()
        for res in report.get("results", []):
            if res.get("status") != "proved":
                fn_name = str(res.get("function", ""))
                goal_name = str(res.get("goal", ""))
                if not fn_name or not goal_name:
                    raise RuntimeError(f"{rel_path}: malformed non-proved result entry: {res}")
                unresolved.add(f"{fn_name}::{goal_name}")
        if not unresolved:
            raise RuntimeError(f"{rel_path}: verdict={verdict} but no unresolved VC records found")
        if not z3_bin:
            raise RuntimeError(f"{rel_path}: z3 binary required to cross-verify {len(unresolved)} unresolved VCs")
        z3_cross_verified = cross_verify_smt2_unresolved(
            kova, z3_bin, kernel_path, unresolved, goals_total, env, kdir, z3_timeout_s
        )
        goals_proved_total = goals_proved + z3_cross_verified
        if goals_proved_total != goals_total:
            raise RuntimeError(
                f"{rel_path}: post-cross-verify goals_proved_total={goals_proved_total} != goals_total={goals_total}"
            )
        effective_verdict = "PROVED_WITH_Z3_CROSSCHECK"

    if not facts_out.is_file():
        raise RuntimeError(f"{rel_path}: kova verify did not write --emit-facts file: {facts_out}")
    raw_facts = strict_json_loads(facts_out.read_text(encoding="utf-8"))
    if raw_facts.get("schema") != PCO_SCHEMA_V1 or raw_facts.get("mode_a_only") is not True:
        raise RuntimeError(f"{rel_path}: invalid emitted facts schema: {raw_facts.get('schema')}")

    normalized_fns: list[dict[str, Any]] = []
    for fn_obj in raw_facts.get("functions", []):
        if not isinstance(fn_obj, dict):
            raise RuntimeError(f"{rel_path}: non-object function entry in emitted facts")
        proof_mode = str(fn_obj.get("proof_mode", ""))
        if proof_mode not in SOUND_PROOF_MODES:
            raise RuntimeError(f"{rel_path}: unsound proof_mode={proof_mode!r} in {fn_obj.get('function')}")
        if int(fn_obj.get("trusted_premise_count", -1)) != 0:
            raise RuntimeError(f"{rel_path}: non-zero trusted_premise_count in {fn_obj.get('function')}")
        fn_fp = str(fn_obj.get("fn_hir_fingerprint", ""))
        if not HEX16_RE.match(fn_fp):
            raise RuntimeError(f"{rel_path}: invalid fn_hir_fingerprint={fn_fp!r}")

        norm_facts: list[dict[str, Any]] = []
        for fact in fn_obj.get("facts", []):
            if not isinstance(fact, dict):
                raise RuntimeError(f"{rel_path}: non-object fact entry")
            fact_kind = str(fact.get("fact", ""))
            line = int(fact.get("line", 0))
            col = int(fact.get("col", -1))
            if fact_kind not in VALID_FACT_KINDS or line <= 0 or col < 0:
                continue
            entry: dict[str, Any] = {
                "col": col,
                "expr_fingerprint": str(fact.get("expr_fingerprint", "")),
                "fact": fact_kind,
                "file": normalize_rel_path(str(fact.get("file", "")), root, rel_path),
                "line": line,
                "vc_goal": str(fact.get("vc_goal", "")),
            }
            for opt_key in ("bit_width", "signed", "site_key", "target_id", "vc_key"):
                if opt_key in fact:
                    entry[opt_key] = fact[opt_key]
            norm_facts.append(entry)

        norm_facts.sort(
            key=lambda x: (
                x["file"],
                x["line"],
                x["col"],
                x["vc_goal"],
                x["fact"],
                x["expr_fingerprint"],
                str(x.get("site_key", "")),
            )
        )
        fn_record: dict[str, Any] = {
            "facts": norm_facts,
            "file": normalize_rel_path(str(fn_obj.get("file", "")), root, rel_path),
            "fn_hir_fingerprint": fn_fp,
            "function": str(fn_obj.get("function", "")),
            "mode": "mode_a",
            "proof_mode": proof_mode,
            "trusted_premise_count": 0,
        }
        if "function_identity" in fn_obj:
            fn_record["function_identity"] = str(fn_obj["function_identity"])
        normalized_fns.append(fn_record)

    normalized_fns.sort(key=lambda x: (x["file"], x["function"], x["fn_hir_fingerprint"]))

    inv = report.get("invalidation", {}) if isinstance(report.get("invalidation"), dict) else {}
    file_sha256 = sha256_file(kernel_path)
    pco_facts_count = sum(len(fn["facts"]) for fn in normalized_fns)

    return {
        "verifier_version": str(raw_facts.get("verifier_version", report.get("verifier_version", "kova-verify-v2"))),
        "scope_digest": str(raw_facts.get("scope_digest", inv.get("scope_digest", ""))),
        "invalidation_digest": str(raw_facts.get("invalidation_digest", inv.get("invalidation_digest", ""))),
        "source_record": {
            "functions_checked": functions_checked,
            "goals_proved_direct": goals_proved,
            "goals_proved_total": goals_proved_total,
            "goals_total": goals_total,
            "path": rel_path,
            "pco_facts": pco_facts_count,
            "pco_functions": len(normalized_fns),
            "scope_digest": str(inv.get("scope_digest", raw_facts.get("scope_digest", ""))),
            "sha256": file_sha256,
            "source_digest": str(inv.get("source_digest", "")),
            "verdict": effective_verdict,
            "z3_cross_verified": z3_cross_verified,
        },
        "functions": normalized_fns,
    }


def generate_bundle(
    root: Path,
    cores_dir: Path,
    out_path: Path,
    kova: Path,
    z3_bin: str | None,
    timeout_ms: int,
    z3_timeout_s: int,
    jobs: int,
) -> dict[str, Any]:
    kernels = discover_kernel_files(cores_dir, root)
    with tempfile.TemporaryDirectory(prefix="kova-self-pco-gen-") as td:
        work_root = Path(td).resolve()
        worker_count = max(1, min(jobs, len(kernels)))
        if worker_count == 1:
            results = [
                verify_single_kernel(kova, z3_bin, root, kp, rel, timeout_ms, z3_timeout_s, work_root)
                for kp, rel in kernels
            ]
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futs = [
                    pool.submit(verify_single_kernel, kova, z3_bin, root, kp, rel, timeout_ms, z3_timeout_s, work_root)
                    for kp, rel in kernels
                ]
                results = [f.result() for f in futs]

    results.sort(key=lambda r: r["source_record"]["path"])
    source_files = [r["source_record"] for r in results]
    all_functions: list[dict[str, Any]] = []
    for r in results:
        all_functions.extend(r["functions"])
    all_functions.sort(key=lambda x: (x["file"], x["function"], x["fn_hir_fingerprint"]))

    verifier_versions = sorted({r["verifier_version"] for r in results if r["verifier_version"]})
    verifier_version = verifier_versions[0] if len(verifier_versions) == 1 else "kova-verify-v2"

    source_root_sha256 = compute_source_root_sha256([(s["path"], s["sha256"]) for s in source_files])
    scope_digest = sha256_bytes(
        "\n".join(f"{r['source_record']['path']}:{r['scope_digest']}" for r in results).encode("utf-8")
    )
    invalidation_digest = sha256_bytes(
        "\n".join(f"{r['source_record']['path']}:{r['invalidation_digest']}" for r in results).encode("utf-8")
    )

    proof_coverage = {
        "functions_verified": sum(s["functions_checked"] for s in source_files),
        "goals_failed": 0,
        "goals_infra_error": 0,
        "goals_proved_direct": sum(s["goals_proved_direct"] for s in source_files),
        "goals_proved_total": sum(s["goals_proved_total"] for s in source_files),
        "goals_total": sum(s["goals_total"] for s in source_files),
        "goals_unknown": 0,
        "goals_unsupported": 0,
        "kernels_total": len(source_files),
        "pco_facts_count": sum(len(fn["facts"]) for fn in all_functions),
        "pco_functions_count": len(all_functions),
        "skipped_targets": 0,
        "trusted_premise_count": 0,
        "z3_cross_verified": sum(s["z3_cross_verified"] for s in source_files),
    }

    doc: dict[str, Any] = {
        "functions": all_functions,
        "invalidation_digest": invalidation_digest,
        "mode": "mode_a",
        "mode_a_only": True,
        "proof_coverage": proof_coverage,
        "schema": PCO_SCHEMA_V1,
        "scope_digest": scope_digest,
        "source_files": source_files,
        "source_root_sha256": source_root_sha256,
        "trusted_premise_count": 0,
        "verifier_version": verifier_version,
    }
    doc["bundle_digest"] = compute_bundle_digest(doc)

    # Atomic write so consumers never observe a partial bundle.
    out_resolved = out_path.resolve()
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_resolved.with_name(f".{out_resolved.name}.tmp.{os.getpid()}")
    tmp_path.write_text(canonical_json_text(doc), encoding="utf-8", newline="\n")
    os.replace(tmp_path, out_resolved)

    # Self-verify immediately (fail-closed).
    errors, _summary = verify_bundle_file(out_resolved, cores_dir, root)
    if errors:
        raise RuntimeError(f"generated bundle failed self-verification: {errors}")
    return doc


def verify_bundle_file(bundle_path: Path, cores_dir: Path, root: Path) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    summary: dict[str, Any] = {
        "bundle": str(bundle_path),
        "ok": False,
    }
    if not bundle_path.is_file():
        errors.append(f"verified facts bundle not found: {bundle_path}")
        return errors, summary

    try:
        raw_text = bundle_path.read_text(encoding="utf-8")
        doc = strict_json_loads(raw_text)
    except (OSError, ValueError, DuplicateKeyError) as exc:
        errors.append(f"invalid VerifiedFactsV1 JSON: {exc}")
        return errors, summary

    if not isinstance(doc, dict):
        errors.append("top-level JSON must be an object")
        return errors, summary

    # 1. Exact Mode-A schema invariants matching compiler/pir/pco_verified_facts.kova
    if doc.get("schema") != PCO_SCHEMA_V1:
        errors.append(f"unexpected schema={doc.get('schema')!r} (expected {PCO_SCHEMA_V1!r})")
    if doc.get("mode_a_only") is not True:
        errors.append(f"mode_a_only must be true, got {doc.get('mode_a_only')!r}")
    if doc.get("mode") != "mode_a":
        errors.append(f"top-level mode must be 'mode_a', got {doc.get('mode')!r}")
    if doc.get("trusted_premise_count") != 0 or isinstance(doc.get("trusted_premise_count"), bool):
        errors.append(f"top-level trusted_premise_count must be 0, got {doc.get('trusted_premise_count')!r}")
    if not isinstance(doc.get("verifier_version"), str) or not doc["verifier_version"]:
        errors.append("missing non-empty verifier_version")

    # 2. Validate functions & facts (strict Mode-A purity)
    functions = doc.get("functions")
    total_facts = 0
    if not isinstance(functions, list):
        errors.append("functions must be an array")
        functions = []
    else:
        for idx, fn_obj in enumerate(functions):
            if not isinstance(fn_obj, dict):
                errors.append(f"functions[{idx}] must be an object")
                continue
            fn_name = fn_obj.get("function")
            fn_file = fn_obj.get("file")
            fn_fp = fn_obj.get("fn_hir_fingerprint")
            proof_mode = fn_obj.get("proof_mode")
            fn_mode = fn_obj.get("mode")
            tpc = fn_obj.get("trusted_premise_count")
            if not isinstance(fn_name, str) or not fn_name:
                errors.append(f"functions[{idx}].function must be non-empty string")
            if not isinstance(fn_file, str) or not fn_file or fn_file.startswith("/") or "\\" in fn_file or ".." in Path(fn_file).parts:
                errors.append(f"functions[{idx}].file must be a deterministic repo-relative POSIX path: {fn_file!r}")
            if not isinstance(fn_fp, str) or not HEX16_RE.match(fn_fp):
                errors.append(f"functions[{idx}].fn_hir_fingerprint must be 16 lowercase hex chars: {fn_fp!r}")
            if proof_mode not in SOUND_PROOF_MODES:
                errors.append(f"functions[{idx}].proof_mode unsound: {proof_mode!r}")
            if fn_mode is not None and fn_mode != "mode_a":
                errors.append(f"functions[{idx}].mode must be 'mode_a': {fn_mode!r}")
            if tpc != 0 or isinstance(tpc, bool):
                errors.append(f"functions[{idx}].trusted_premise_count must be 0: {tpc!r}")
            if fn_obj.get("has_trusted_premises") is True or fn_obj.get("uses_builtin_assume") is True:
                errors.append(f"functions[{idx}] carries Mode-B taint flags")
            fn_facts = fn_obj.get("facts")
            if not isinstance(fn_facts, list):
                errors.append(f"functions[{idx}].facts must be an array")
                continue
            for fidx, fact in enumerate(fn_facts):
                if not isinstance(fact, dict):
                    errors.append(f"functions[{idx}].facts[{fidx}] must be an object")
                    continue
                fkind = fact.get("fact")
                fline = fact.get("line")
                fcol = fact.get("col")
                ffile = fact.get("file")
                if fkind not in VALID_FACT_KINDS:
                    errors.append(f"functions[{idx}].facts[{fidx}].fact invalid: {fkind!r}")
                if not isinstance(fline, int) or isinstance(fline, bool) or fline <= 0:
                    errors.append(f"functions[{idx}].facts[{fidx}].line must be > 0: {fline!r}")
                if not isinstance(fcol, int) or isinstance(fcol, bool) or fcol < 0:
                    errors.append(f"functions[{idx}].facts[{fidx}].col must be >= 0: {fcol!r}")
                if not isinstance(ffile, str) or not ffile or ffile.startswith("/") or "\\" in ffile or ".." in Path(ffile).parts:
                    errors.append(f"functions[{idx}].facts[{fidx}].file must be repo-relative POSIX path: {ffile!r}")
                if fact.get("has_trusted_premises") is True:
                    errors.append(f"functions[{idx}].facts[{fidx}] has_trusted_premises=true")
                if "trusted_premise_count" in fact and fact["trusted_premise_count"] != 0:
                    errors.append(f"functions[{idx}].facts[{fidx}] trusted_premise_count!=0")
                if "mode" in fact and fact["mode"] != "mode_a":
                    errors.append(f"functions[{idx}].facts[{fidx}] mode!=mode_a")
                if "proof_mode" in fact and fact["proof_mode"] not in SOUND_PROOF_MODES:
                    errors.append(f"functions[{idx}].facts[{fidx}] unsound proof_mode")
                total_facts += 1

    # 3. Source SHA-256 binding against live files in cores_dir
    try:
        disk_kernels = discover_kernel_files(cores_dir, root)
    except RuntimeError as exc:
        errors.append(str(exc))
        disk_kernels = []

    disk_hashes: dict[str, str] = {rel: sha256_file(kp) for kp, rel in disk_kernels}
    source_files = doc.get("source_files")
    if not isinstance(source_files, list) or not source_files:
        errors.append("missing non-empty source_files manifest")
        source_files = []
    else:
        bundle_hashes: dict[str, str] = {}
        for idx, rec in enumerate(source_files):
            if not isinstance(rec, dict):
                errors.append(f"source_files[{idx}] must be an object")
                continue
            rel = rec.get("path")
            digest = rec.get("sha256")
            if not isinstance(rel, str) or not rel:
                errors.append(f"source_files[{idx}].path missing")
                continue
            if rel in bundle_hashes:
                errors.append(f"duplicate source_files entry: {rel}")
                continue
            if not isinstance(digest, str) or not SHA256_RE.match(digest):
                errors.append(f"source_files[{idx}].sha256 invalid: {digest!r}")
                continue
            bundle_hashes[rel] = digest

        missing_on_disk = sorted(set(bundle_hashes) - set(disk_hashes))
        unverified_on_disk = sorted(set(disk_hashes) - set(bundle_hashes))
        if missing_on_disk:
            errors.append(f"bundle references missing source file(s): {missing_on_disk}")
        if unverified_on_disk:
            errors.append(f"unverified source file(s) present in {cores_dir}: {unverified_on_disk}")
        for rel in sorted(set(bundle_hashes) & set(disk_hashes)):
            if bundle_hashes[rel] != disk_hashes[rel]:
                errors.append(
                    f"source SHA-256 drift for {rel}: bundle={bundle_hashes[rel][:16]} disk={disk_hashes[rel][:16]}"
                )

    expected_root_sha = compute_source_root_sha256(list(disk_hashes.items())) if disk_hashes else ""
    recorded_root_sha = doc.get("source_root_sha256")
    if not isinstance(recorded_root_sha, str) or not SHA256_RE.match(recorded_root_sha):
        errors.append(f"missing or invalid source_root_sha256: {recorded_root_sha!r}")
    elif expected_root_sha and recorded_root_sha != expected_root_sha:
        errors.append(
            f"source_root_sha256 mismatch: bundle={recorded_root_sha[:16]} disk={expected_root_sha[:16]}"
        )

    # 4. Proof coverage integrity
    cov = doc.get("proof_coverage")
    if not isinstance(cov, dict):
        errors.append("missing proof_coverage object")
    else:
        for zero_field in ("goals_failed", "goals_infra_error", "goals_unknown", "goals_unsupported", "skipped_targets", "trusted_premise_count"):
            if cov.get(zero_field) != 0:
                errors.append(f"proof_coverage.{zero_field} must be 0, got {cov.get(zero_field)!r}")
        gtotal = cov.get("goals_total", 0)
        gproved = cov.get("goals_proved_total", 0)
        if not isinstance(gtotal, int) or gtotal <= 0 or gproved != gtotal:
            errors.append(f"incomplete proof coverage: proved={gproved}/{gtotal}")
        if cov.get("kernels_total") != len(source_files):
            errors.append(f"proof_coverage.kernels_total={cov.get('kernels_total')} != len(source_files)={len(source_files)}")
        if cov.get("pco_functions_count") != len(functions):
            errors.append(f"proof_coverage.pco_functions_count={cov.get('pco_functions_count')} != len(functions)={len(functions)}")
        if cov.get("pco_facts_count") != total_facts or total_facts <= 0:
            errors.append(f"proof_coverage.pco_facts_count={cov.get('pco_facts_count')} mismatch or zero (actual={total_facts})")

    # 5. Tamper-evident bundle digest check
    expected_bundle_digest = compute_bundle_digest(doc)
    recorded_bundle_digest = doc.get("bundle_digest")
    if not isinstance(recorded_bundle_digest, str) or not SHA256_RE.match(recorded_bundle_digest):
        errors.append(f"missing or invalid bundle_digest: {recorded_bundle_digest!r}")
    elif recorded_bundle_digest != expected_bundle_digest:
        errors.append(
            f"bundle_digest mismatch (tampered facts bundle): recorded={recorded_bundle_digest[:16]} computed={expected_bundle_digest[:16]}"
        )

    summary.update({
        "ok": len(errors) == 0,
        "schema": doc.get("schema"),
        "verifier_version": doc.get("verifier_version"),
        "source_root_sha256": recorded_root_sha,
        "bundle_digest": recorded_bundle_digest,
        "kernels_total": len(source_files),
        "pco_functions": len(functions),
        "pco_facts": total_facts,
        "goals_proved_total": cov.get("goals_proved_total", 0) if isinstance(cov, dict) else 0,
        "goals_total": cov.get("goals_total", 0) if isinstance(cov, dict) else 0,
        "errors": errors,
    })
    return errors, summary


def verify_optimization_evidence_file(evidence_path: Path, binary_path: Path | None = None) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    summary: dict[str, Any] = {
        "evidence": str(evidence_path),
        "ok": False,
    }
    if binary_path is not None and not binary_path.is_file():
        errors.append(f"associated binary not found: {binary_path}")
    if not evidence_path.is_file():
        errors.append(f"optimization evidence manifest not found: {evidence_path}")
        return errors, summary

    try:
        doc = strict_json_loads(evidence_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, DuplicateKeyError) as exc:
        errors.append(f"invalid optimization evidence JSON: {exc}")
        return errors, summary

    if not isinstance(doc, dict):
        errors.append("optimization evidence must be a JSON object")
        return errors, summary

    if doc.get("schema") != OPT_EVIDENCE_SCHEMA_V1:
        errors.append(f"unexpected evidence schema={doc.get('schema')!r} (expected {OPT_EVIDENCE_SCHEMA_V1!r})")

    for req in (
        "artifact_digest",
        "build_id",
        "code_epoch",
        "codegen_config_digest",
        "compiler_digest",
        "input_cbpir_digest",
        "manifest_digest",
        "output_cbpir_digest",
        "target_triple",
    ):
        val = doc.get(req)
        if not isinstance(val, str) or not val:
            errors.append(f"missing non-empty evidence field {req!r}")

    for zero_field in (
        "duplicate_authorities",
        "orphan_removed_checks",
        "quarantined_authorities",
        "stale_authorities",
        "uncovered_authorized_removals",
        "uncovered_count",
    ):
        if doc.get(zero_field) != 0:
            errors.append(f"evidence.{zero_field} must be 0, got {doc.get(zero_field)!r}")

    removed = doc.get("removed_count")
    validated = doc.get("validated_count")
    reconciled = doc.get("reconciled")
    rows = doc.get("rows")
    if not isinstance(rows, list):
        errors.append("evidence.rows must be a list")
    elif not (removed == validated == reconciled == len(rows)):
        errors.append(
            f"evidence reconciliation mismatch: removed={removed} validated={validated} reconciled={reconciled} rows={len(rows)}"
        )

    cov = doc.get("coverage")
    if not isinstance(cov, dict) or cov.get("structured_cbpir") != "validated":
        errors.append(f"evidence.coverage.structured_cbpir must be 'validated', got {cov!r}")

    summary.update({
        "ok": len(errors) == 0,
        "schema": doc.get("schema"),
        "target_triple": doc.get("target_triple"),
        "build_id": doc.get("build_id"),
        "manifest_digest": doc.get("manifest_digest"),
        "removed_count": removed,
        "validated_count": validated,
        "reconciled": reconciled,
        "phase_digests_count": len(doc.get("phase_digests", [])) if isinstance(doc.get("phase_digests"), list) else 0,
        "errors": errors,
    })
    return errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Repository root directory")
    parser.add_argument("--cores-dir", type=Path, default=None, help="Directory of verify_cores *.kova files")
    parser.add_argument("--out", type=Path, default=None, help="Output verified_facts.json path (generate mode)")
    parser.add_argument("--kova", type=str, default=None, help="Path to kova compiler binary")
    parser.add_argument("--solver", type=str, default=None, help="Optional path to z3 solver binary")
    parser.add_argument("--timeout-ms", type=int, default=30000, help="Per-VC kova verify timeout in ms")
    parser.add_argument("--z3-timeout-s", type=int, default=60, help="Per-VC direct Z3 cross-check timeout in seconds")
    parser.add_argument("--jobs", type=int, default=4, help="Parallel kernel verification jobs")
    parser.add_argument("--verify", type=Path, default=None, help="Verify an existing verified_facts.json fail-closed")
    parser.add_argument("--verify-evidence", type=Path, default=None, help="Verify a .kova.opt-evidence.json manifest")
    parser.add_argument("--binary", type=Path, default=None, help="Optional compiled binary path for --verify-evidence")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary to stdout")
    args = parser.parse_args(argv)

    root = args.root.expanduser().resolve()
    cores_dir = (args.cores_dir.expanduser() if args.cores_dir else root / DEFAULT_CORES_REL).resolve()

    if args.verify_evidence is not None:
        errors, summary = verify_optimization_evidence_file(
            args.verify_evidence.expanduser().resolve(),
            args.binary.expanduser().resolve() if args.binary else None,
        )
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        elif errors:
            for e in errors:
                print(f"ERROR: {e}", file=sys.stderr)
        else:
            print(
                f"PASS: verified optimization evidence {args.verify_evidence} "
                f"(target={summary['target_triple']}, reconciled={summary['reconciled']}, "
                f"phases={summary['phase_digests_count']})"
            )
        return 0 if not errors else 1

    if args.verify is not None:
        errors, summary = verify_bundle_file(args.verify.expanduser().resolve(), cores_dir, root)
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        elif errors:
            for e in errors:
                print(f"ERROR: {e}", file=sys.stderr)
        else:
            print(
                f"PASS: verified {summary['kernels_total']} verify_cores kernels "
                f"({summary['goals_proved_total']}/{summary['goals_total']} Z3 goals, "
                f"{summary['pco_functions']} PCO fns, {summary['pco_facts']} PCO facts, "
                f"source_root_sha256={summary['source_root_sha256'][:16]})"
            )
        return 0 if not errors else 1

    out_path = (args.out.expanduser() if args.out else root / DEFAULT_OUT_REL).resolve()
    try:
        kova = resolve_kova_bin(args.kova, root)
        z3_bin = resolve_z3_bin(args.solver)
        doc = generate_bundle(
            root=root,
            cores_dir=cores_dir,
            out_path=out_path,
            kova=kova,
            z3_bin=z3_bin,
            timeout_ms=args.timeout_ms,
            z3_timeout_s=args.z3_timeout_s,
            jobs=args.jobs,
        )
    except Exception as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    cov = doc["proof_coverage"]
    if args.json:
        print(json.dumps({
            "ok": True,
            "out": str(out_path),
            "schema": doc["schema"],
            "source_root_sha256": doc["source_root_sha256"],
            "bundle_digest": doc["bundle_digest"],
            "proof_coverage": cov,
        }, indent=2, sort_keys=True))
    else:
        print(
            f"Wrote {out_path} ({cov['kernels_total']} kernels, "
            f"{cov['goals_proved_total']}/{cov['goals_total']} Z3 goals, "
            f"{cov['pco_functions_count']} PCO fns, {cov['pco_facts_count']} PCO facts, "
            f"source_root_sha256={doc['source_root_sha256'][:16]})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
