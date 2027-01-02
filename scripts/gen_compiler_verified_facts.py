#!/usr/bin/env python3
"""Deterministic generator and fail-closed verifier for Kova's cross-OS
formal-verification attestation manifest (`cmake/verified_facts/compiler_v2_verify_cores.facts.json`)
and `kova.optimization-evidence.v1` cryptographic verifier.

Runs `kova verify --emit-facts` across all pure formally verified compiler kernels
under `compiler/v2/verify_cores/*.kova`, enforces Mode-A soundness and strict
timeout-only Z3 `.smt2` cross-verification (never allowing `INFRA_ERROR` fallback),
strips all host/target-specific fields so Linux/macOS/Windows regenerate byte-identical
JSON, and binds every kernel file's exact SHA-256 and tamper-evident `bundle_digest`.

Note on FV-053 PCO architecture:
  - The checked-in JSON manifest is a target-agnostic, source-SHA-256-bound
    formal verification attestation & proof-coverage manifest compatible with
    `stage1.pir.pco_verified_facts.pco_parse_verified_facts_json`.
  - Real native PCO check elision uses `kova build --use-verified-facts=live`
    (which emits cryptographically bound `<output>.kova.opt-evidence.json` verified
    by `--verify-evidence`).

Modes:
  1. Generate (default):
       python3 scripts/gen_compiler_verified_facts.py --kova /path/to/kova
  2. Offline fail-closed verification (zero Z3 invocations, safe for CMake/CI):
       python3 scripts/gen_compiler_verified_facts.py --verify cmake/verified_facts/compiler_v2_verify_cores.facts.json
  3. Cryptographic optimization evidence verification (`kova.optimization-evidence.v1`):
       python3 scripts/gen_compiler_verified_facts.py --verify-evidence path/to/bin.kova.opt-evidence.json --binary path/to/bin
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORES_REL = Path("compiler/v2/verify_cores")
DEFAULT_OUT_REL = Path("cmake/verified_facts/compiler_v2_verify_cores.facts.json")
EXE_SUFFIX = ".exe" if os.name == "nt" else ""

PCO_SCHEMA_V1 = "kova.verify.facts.v1"
OPT_EVIDENCE_SCHEMA_V1 = "kova.optimization-evidence.v1"

SOUND_PROOF_MODES = frozenset({"exact", "inductive", "mode_a"})
VALID_VERDICTS = frozenset({"PROVED", "PROVED_WITH_Z3_CROSSCHECK"})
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
ALLOWED_TOP_LEVEL_KEYS = frozenset({
    "bundle_digest",
    "functions",
    "mode",
    "mode_a_only",
    "proof_coverage",
    "schema",
    "source_files",
    "source_root_sha256",
    "trusted_premise_count",
    "verifier_version",
})
ALLOWED_SOURCE_FILE_KEYS = frozenset({
    "functions_checked",
    "goals_proved_direct",
    "goals_proved_total",
    "goals_total",
    "path",
    "pco_facts",
    "pco_functions",
    "sha256",
    "verdict",
    "z3_cross_verified",
})
ALLOWED_FN_KEYS = frozenset({
    "facts",
    "file",
    "fn_hir_fingerprint",
    "function",
    "mode",
    "proof_mode",
    "trusted_premise_count",
})
ALLOWED_FACT_KEYS = frozenset({
    "bit_width",
    "col",
    "expr_fingerprint",
    "fact",
    "file",
    "line",
    "signed",
    "vc_goal",
})
FORBIDDEN_HOST_SPECIFIC_KEYS = frozenset({
    "function_identity",
    "invalidation_digest",
    "scope_digest",
    "site_key",
    "source_digest",
    "target_id",
    "vc_key",
})

HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
VC_HEADER_RE = re.compile(r"^;\s*kova verify VC:\s*(\S+::\S+)\s*$", re.MULTILINE)
VC_SOURCE_RE = re.compile(r"^;\s*source:\s*.+:(\d+):(\d+)\s*$", re.MULTILINE)

# Pure-Python iterative BLAKE3-256 (stdlib-only fallback when `blake3` package is absent).
_B3_MASK32 = 0xFFFFFFFF
_B3_IV = (
    0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
    0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19,
)
_B3_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_B3_LANES = (
    (0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
    (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14),
)
_B3_BLOCK = struct.Struct("<16I")


def _b3_compress(cv: tuple[int, ...], block: bytes, counter: int, size: int, flags: int) -> tuple[int, ...]:
    s = [*cv, *_B3_IV[:4], counter & _B3_MASK32, counter >> 32, size, flags]
    m = _B3_BLOCK.unpack(block.ljust(64, b"\0"))
    for _ in range(7):
        for i, (a, b, c, d) in enumerate(_B3_LANES):
            for w, r1, r2 in ((m[2 * i], 16, 12), (m[2 * i + 1], 8, 7)):
                s[a] = (s[a] + s[b] + w) & _B3_MASK32
                x = s[d] ^ s[a]
                s[d] = ((x >> r1) | (x << (32 - r1))) & _B3_MASK32
                s[c] = (s[c] + s[d]) & _B3_MASK32
                x = s[b] ^ s[c]
                s[b] = ((x >> r2) | (x << (32 - r2))) & _B3_MASK32
        m = tuple(m[i] for i in _B3_PERM)
    return tuple(a ^ b for a, b in zip(s[:8], s[8:]))


def blake3_hex(data: bytes) -> str:
    try:
        import blake3 as _b3  # type: ignore[import-not-found]
        return _b3.blake3(data).hexdigest()
    except ImportError:
        pass
    n = len(data)
    if n == 0:
        return struct.pack("<8I", *_b3_compress(_B3_IV, b"", 0, 0, 1 | 2 | 8)).hex()
    cv_stack: list[tuple[int, ...]] = []
    total_chunks = (n + 1023) // 1024
    for chunk_idx in range(total_chunks):
        chunk = data[chunk_idx * 1024 : (chunk_idx + 1) * 1024]
        cv = _B3_IV
        last_blk = max(0, (len(chunk) - 1) // 64)
        for bi in range(last_blk):
            blk = chunk[bi * 64 : (bi + 1) * 64]
            cv = _b3_compress(cv, blk, chunk_idx, 64, 1 if bi == 0 else 0)
        blk = chunk[last_blk * 64 :]
        flags = 2 | (1 if last_blk == 0 else 0)
        if total_chunks == 1:
            return struct.pack("<8I", *_b3_compress(cv, blk, chunk_idx, len(blk), flags | 8)).hex()
        cv = _b3_compress(cv, blk, chunk_idx, len(blk), flags)
        if chunk_idx + 1 < total_chunks:
            c = chunk_idx + 1
            while (c & 1) == 0:
                left = cv_stack.pop()
                cv = _b3_compress(_B3_IV, _B3_BLOCK.pack(*left, *cv), 0, 64, 4)
                c >>= 1
            cv_stack.append(cv)
        else:
            while cv_stack:
                left = cv_stack.pop()
                parent_flags = 4 | (8 if not cv_stack else 0)
                cv = _b3_compress(_B3_IV, _B3_BLOCK.pack(*left, *cv), 0, 64, parent_flags)
            return struct.pack("<8I", *cv).hex()
    return struct.pack("<8I", *_B3_IV).hex()


def blake3_file_hex(path: Path) -> str:
    try:
        import blake3 as _b3  # type: ignore[import-not-found]
        h = _b3.blake3()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except ImportError:
        pass
    b3sum = shutil.which("b3sum")
    if b3sum:
        res = subprocess.run([b3sum, "--no-names", str(path)], capture_output=True, text=True)
        digest = res.stdout.strip()
        if res.returncode == 0 and HEX64_RE.match(digest):
            return digest
    return blake3_hex(path.read_bytes())


def is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_safe_repo_rel_posix(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("/") or "\\" in value or ":" in value:
        return False
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return True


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
    if not p.is_absolute():
        norm = Path(path_str.replace("\\", "/")).as_posix()
        if is_safe_repo_rel_posix(norm):
            return norm
    return fallback_rel


def compute_source_root_sha256(entries: list[tuple[str, str]]) -> str:
    lines = [f"{digest}  {rel_path}\n" for rel_path, digest in sorted(entries, key=lambda item: item[0])]
    return sha256_bytes("".join(lines).encode("utf-8"))


def compute_bundle_digest(doc: dict[str, Any]) -> str:
    # Bind EVERY top-level key except bundle_digest itself.
    payload = {k: v for k, v in doc.items() if k != "bundle_digest"}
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
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]) / f"kova{EXE_SUFFIX}")
    found = shutil.which("kova")
    if found:
        candidates.append(Path(found))
    candidates.extend([
        root / "build" / f"kova{EXE_SUFFIX}",
        root / "build-mac-rel" / f"kova{EXE_SUFFIX}",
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


def cross_verify_smt2_timeout_vcs(
    kova: Path,
    z3_bin: str,
    kernel_path: Path,
    timeout_keys: Counter[tuple[str, int, int]],
    expected_total: int,
    env: dict[str, str],
    work_dir: Path,
    z3_timeout_s: int,
) -> int:
    """Strictly cross-verify ONLY pure TIMEOUT VCs via direct Z3 on emitted .smt2."""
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

    seen_exact_smt: set[tuple[str, int, int, str]] = set()
    to_solve: list[tuple[tuple[str, int, int], Path, str]] = []
    for smt in smt_files:
        raw = smt.read_bytes()
        if not raw or b"\x00" in raw or raw.count(b"(") != raw.count(b")"):
            raise RuntimeError(f"{kernel_path.name}: corrupt .smt2 script {smt.name}")
        text = raw.decode("utf-8", errors="strict")
        if text.count("(check-sat)") != 1:
            raise RuntimeError(f"{kernel_path.name}: {smt.name} must contain exactly one (check-sat)")
        if "trusted_premise" in text or "builtin.assume" in text:
            raise RuntimeError(f"{kernel_path.name}: {smt.name} contains Mode-B taint marker")
        m = VC_HEADER_RE.search(text)
        ms = VC_SOURCE_RE.search(text)
        if not m or not ms:
            raise RuntimeError(f"{kernel_path.name}: missing VC/source header in {smt.name}")
        vc_id = m.group(1)
        vc_line = int(ms.group(1))
        vc_col = int(ms.group(2))
        key = (vc_id, vc_line, vc_col)
        exact_sig = (vc_id, vc_line, vc_col, sha256_bytes(raw))
        if exact_sig in seen_exact_smt:
            raise RuntimeError(f"{kernel_path.name}: duplicate identical .smt2 VC {vc_id!r} at {vc_line}:{vc_col}")
        seen_exact_smt.add(exact_sig)
        if key in timeout_keys:
            expected = "sat" if vc_id.endswith("::premise_consistency") else "unsat"
            to_solve.append((key, smt, expected))

    def _run_z3_one(item: tuple[tuple[str, int, int], Path, str]) -> tuple[str, int, int]:
        key, smt, expected = item
        vc_id, vc_line, vc_col = key
        zr = subprocess.run([z3_bin, f"-T:{z3_timeout_s}", str(smt)], capture_output=True, text=True)
        stdout_lines = [ln.strip() for ln in zr.stdout.strip().splitlines() if ln.strip()]
        stderr_clean = zr.stderr.strip()
        if zr.returncode != 0 or stderr_clean != "" or stdout_lines != [expected]:
            raise RuntimeError(
                f"{kernel_path.name}: direct Z3 failed on {vc_id}@{vc_line}:{vc_col} "
                f"(rc={zr.returncode}, stdout={stdout_lines!r}, stderr={stderr_clean!r}, expected=[{expected!r}])"
            )
        return key

    proved_by_key: Counter[tuple[str, int, int]] = Counter()
    if len(to_solve) <= 1:
        for item in to_solve:
            proved_by_key[_run_z3_one(item)] += 1
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(to_solve))) as pool:
            for key in pool.map(_run_z3_one, to_solve):
                proved_by_key[key] += 1

    # Every timeout VC (including exact multiplicity) must be matched and proved;
    # if a key had multiple emitted paths with identical (fn::goal, line, col), every
    # matching path was proved so proved_by_key[k] >= timeout_keys[k].
    for key, need in timeout_keys.items():
        got = proved_by_key.get(key, 0)
        if got < need:
            raise RuntimeError(
                f"{kernel_path.name}: timeout VC {key} proved {got} < required {need}"
            )
    return sum(timeout_keys.values())


def verify_single_kernel(
    kova: Path,
    z3_bin: str | None,
    root: Path,
    kernel_path: Path,
    rel_path: str,
    timeout_ms: int,
    rlimit: int,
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
    if rlimit > 0:
        cmd.extend(["--rlimit", str(rlimit)])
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

    if functions_checked <= 0 or goals_total <= 0:
        raise RuntimeError(f"{rel_path}: expected functions>0 and goals_total>0, got {summary}")
    # Fail closed on ANY failure, unknown, unsupported, infra_error, skip, or Mode-B premise!
    if any(v != 0 for v in (goals_failed, goals_unknown, goals_unsupported, goals_infra, skipped, trusted, assumes)):
        raise RuntimeError(
            f"{rel_path}: soundness/infra failure (never allowed in fallback): "
            f"failed={goals_failed} unknown={goals_unknown} unsupported={goals_unsupported} "
            f"infra={goals_infra} skipped={skipped} trusted={trusted} assume={assumes}"
        )

    verdict = str(report.get("verdict", ""))
    goals_proved_total = goals_proved
    z3_cross_verified = 0

    if verdict == "PROVED" and proc.returncode == 0 and goals_proved == goals_total and goals_timeout == 0:
        effective_verdict = "PROVED"
    else:
        # Strict fallback gate: EXCLUSIVELY pure TIMEOUT (rc=10, goals_infra=0, proved+timeout==total).
        if not (
            verdict == "TIMEOUT"
            and proc.returncode == 10
            and goals_timeout > 0
            and goals_proved + goals_timeout == goals_total
        ):
            raise RuntimeError(
                f"{rel_path}: disallowed verification state verdict={verdict!r} rc={proc.returncode} summary={summary}"
            )
        timeout_keys: Counter[tuple[str, int, int]] = Counter()
        for res in report.get("results", []):
            st = res.get("status")
            if st == "proved":
                continue
            if st != "timeout":
                raise RuntimeError(f"{rel_path}: non-timeout unresolved VC status={st!r}: {res}")
            fn_name = str(res.get("function", ""))
            goal_name = str(res.get("goal", ""))
            line = res.get("line")
            col = res.get("col")
            if not fn_name or not goal_name or not is_strict_int(line) or not is_strict_int(col):
                raise RuntimeError(f"{rel_path}: malformed timeout result entry: {res}")
            timeout_keys[(f"{fn_name}::{goal_name}", line, col)] += 1
        if sum(timeout_keys.values()) != goals_timeout:
            raise RuntimeError(
                f"{rel_path}: timeout result count {sum(timeout_keys.values())} != summary.goals_timeout {goals_timeout}"
            )
        if not z3_bin:
            raise RuntimeError(f"{rel_path}: z3 binary required to cross-verify {goals_timeout} timeout VCs")
        z3_cross_verified = cross_verify_smt2_timeout_vcs(
            kova, z3_bin, kernel_path, timeout_keys, goals_total, env, kdir, z3_timeout_s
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
        if not is_strict_int(fn_obj.get("trusted_premise_count")) or fn_obj.get("trusted_premise_count") != 0:
            raise RuntimeError(f"{rel_path}: non-zero trusted_premise_count in {fn_obj.get('function')}")
        fn_fp = str(fn_obj.get("fn_hir_fingerprint", ""))
        if not HEX16_RE.match(fn_fp):
            raise RuntimeError(f"{rel_path}: invalid fn_hir_fingerprint={fn_fp!r}")

        # Strip all host/target-specific fields (target_id, site_key, vc_key, function_identity)
        # so regenerating on Linux, macOS, or Windows produces byte-identical canonical JSON.
        norm_facts: list[dict[str, Any]] = []
        for fact in fn_obj.get("facts", []):
            if not isinstance(fact, dict):
                raise RuntimeError(f"{rel_path}: non-object fact entry")
            fact_kind = str(fact.get("fact", ""))
            line = fact.get("line")
            col = fact.get("col")
            expr_fp = str(fact.get("expr_fingerprint", ""))
            if (
                fact_kind not in VALID_FACT_KINDS
                or not is_strict_int(line)
                or line <= 0
                or not is_strict_int(col)
                or col < 0
                or not HEX16_RE.match(expr_fp)
            ):
                continue
            entry: dict[str, Any] = {
                "col": col,
                "expr_fingerprint": expr_fp,
                "fact": fact_kind,
                "file": normalize_rel_path(str(fact.get("file", "")), root, rel_path),
                "line": line,
                "vc_goal": str(fact.get("vc_goal", "")),
            }
            if is_strict_int(fact.get("bit_width")) and fact["bit_width"] > 0:
                entry["bit_width"] = fact["bit_width"]
            if isinstance(fact.get("signed"), bool):
                entry["signed"] = fact["signed"]
            norm_facts.append(entry)

        norm_facts.sort(
            key=lambda x: (
                x["file"],
                x["line"],
                x["col"],
                x["vc_goal"],
                x["fact"],
                x["expr_fingerprint"],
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
        normalized_fns.append(fn_record)

    normalized_fns.sort(key=lambda x: (x["file"], x["function"], x["fn_hir_fingerprint"]))

    file_sha256 = sha256_file(kernel_path)
    pco_facts_count = sum(len(fn["facts"]) for fn in normalized_fns)

    return {
        "verifier_version": str(raw_facts.get("verifier_version", report.get("verifier_version", "kova-verify-v2"))),
        "source_record": {
            "functions_checked": functions_checked,
            "goals_proved_direct": goals_proved,
            "goals_proved_total": goals_proved_total,
            "goals_total": goals_total,
            "path": rel_path,
            "pco_facts": pco_facts_count,
            "pco_functions": len(normalized_fns),
            "sha256": file_sha256,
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
    rlimit: int,
    z3_timeout_s: int,
    jobs: int,
) -> dict[str, Any]:
    kernels = discover_kernel_files(cores_dir, root)
    with tempfile.TemporaryDirectory(prefix="kova-self-pco-gen-") as td:
        work_root = Path(td).resolve()
        worker_count = max(1, min(jobs, len(kernels)))
        if worker_count == 1:
            results = [
                verify_single_kernel(kova, z3_bin, root, kp, rel, timeout_ms, rlimit, z3_timeout_s, work_root)
                for kp, rel in kernels
            ]
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futs = [
                    pool.submit(
                        verify_single_kernel, kova, z3_bin, root, kp, rel, timeout_ms, rlimit, z3_timeout_s, work_root
                    )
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
        "mode": "mode_a",
        "mode_a_only": True,
        "proof_coverage": proof_coverage,
        "schema": PCO_SCHEMA_V1,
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

    # 1. Exact closed top-level key allowlist + Mode-A schema invariants
    unknown_top = sorted(set(doc.keys()) - ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        errors.append(f"unexpected top-level key(s) in bundle: {unknown_top}")
    if doc.get("schema") != PCO_SCHEMA_V1:
        errors.append(f"unexpected schema={doc.get('schema')!r} (expected {PCO_SCHEMA_V1!r})")
    if doc.get("mode_a_only") is not True:
        errors.append(f"mode_a_only must be true, got {doc.get('mode_a_only')!r}")
    if doc.get("mode") != "mode_a":
        errors.append(f"top-level mode must be 'mode_a', got {doc.get('mode')!r}")
    if not is_strict_int(doc.get("trusted_premise_count")) or doc.get("trusted_premise_count") != 0:
        errors.append(f"top-level trusted_premise_count must be 0, got {doc.get('trusted_premise_count')!r}")
    if not isinstance(doc.get("verifier_version"), str) or not doc["verifier_version"]:
        errors.append("missing non-empty verifier_version")

    # 2. Discover live disk kernels first so EVERY file reference can be membership-checked.
    try:
        disk_kernels = discover_kernel_files(cores_dir, root)
    except RuntimeError as exc:
        errors.append(str(exc))
        disk_kernels = []
    disk_hashes: dict[str, str] = {rel: sha256_file(kp) for kp, rel in disk_kernels}

    # 3. Validate functions & facts (strict Mode-A purity + target-agnostic closed keys + disk membership)
    functions = doc.get("functions")
    total_facts = 0
    fn_count_by_file: dict[str, int] = {}
    fact_count_by_file: dict[str, int] = {}
    if not isinstance(functions, list):
        errors.append("functions must be an array")
        functions = []
    else:
        for idx, fn_obj in enumerate(functions):
            if not isinstance(fn_obj, dict):
                errors.append(f"functions[{idx}] must be an object")
                continue
            bad_fn_keys = sorted(set(fn_obj.keys()) - ALLOWED_FN_KEYS)
            if bad_fn_keys:
                errors.append(f"functions[{idx}] has disallowed/host-specific key(s): {bad_fn_keys}")
            fn_name = fn_obj.get("function")
            fn_file = fn_obj.get("file")
            fn_fp = fn_obj.get("fn_hir_fingerprint")
            proof_mode = fn_obj.get("proof_mode")
            fn_mode = fn_obj.get("mode")
            tpc = fn_obj.get("trusted_premise_count")
            if not isinstance(fn_name, str) or not fn_name:
                errors.append(f"functions[{idx}].function must be non-empty string")
            if not is_safe_repo_rel_posix(fn_file):
                errors.append(f"functions[{idx}].file must be a deterministic repo-relative POSIX path: {fn_file!r}")
            elif disk_hashes and fn_file not in disk_hashes:
                errors.append(f"functions[{idx}].file is not a verified kernel in {cores_dir}: {fn_file!r}")
            if not isinstance(fn_fp, str) or not HEX16_RE.match(fn_fp):
                errors.append(f"functions[{idx}].fn_hir_fingerprint must be 16 lowercase hex chars: {fn_fp!r}")
            if proof_mode not in SOUND_PROOF_MODES:
                errors.append(f"functions[{idx}].proof_mode unsound: {proof_mode!r}")
            if fn_mode != "mode_a":
                errors.append(f"functions[{idx}].mode must be 'mode_a': {fn_mode!r}")
            if not is_strict_int(tpc) or tpc != 0:
                errors.append(f"functions[{idx}].trusted_premise_count must be 0: {tpc!r}")
            fn_facts = fn_obj.get("facts")
            if not isinstance(fn_facts, list):
                errors.append(f"functions[{idx}].facts must be an array")
                continue
            if isinstance(fn_file, str):
                fn_count_by_file[fn_file] = fn_count_by_file.get(fn_file, 0) + 1
            for fidx, fact in enumerate(fn_facts):
                if not isinstance(fact, dict):
                    errors.append(f"functions[{idx}].facts[{fidx}] must be an object")
                    continue
                bad_fact_keys = sorted(set(fact.keys()) - ALLOWED_FACT_KEYS)
                if bad_fact_keys:
                    errors.append(f"functions[{idx}].facts[{fidx}] has disallowed/host-specific key(s): {bad_fact_keys}")
                fkind = fact.get("fact")
                fline = fact.get("line")
                fcol = fact.get("col")
                ffile = fact.get("file")
                fexpr = fact.get("expr_fingerprint")
                fgoal = fact.get("vc_goal")
                if fkind not in VALID_FACT_KINDS:
                    errors.append(f"functions[{idx}].facts[{fidx}].fact invalid: {fkind!r}")
                if not is_strict_int(fline) or fline <= 0:
                    errors.append(f"functions[{idx}].facts[{fidx}].line must be strict int > 0: {fline!r}")
                if not is_strict_int(fcol) or fcol < 0:
                    errors.append(f"functions[{idx}].facts[{fidx}].col must be strict int >= 0: {fcol!r}")
                if not isinstance(fexpr, str) or not HEX16_RE.match(fexpr):
                    errors.append(f"functions[{idx}].facts[{fidx}].expr_fingerprint invalid: {fexpr!r}")
                if not isinstance(fgoal, str) or not fgoal:
                    errors.append(f"functions[{idx}].facts[{fidx}].vc_goal must be non-empty string")
                if not is_safe_repo_rel_posix(ffile):
                    errors.append(f"functions[{idx}].facts[{fidx}].file must be repo-relative POSIX path: {ffile!r}")
                elif disk_hashes and ffile not in disk_hashes:
                    errors.append(f"functions[{idx}].facts[{fidx}].file not in {cores_dir}: {ffile!r}")
                if "bit_width" in fact and (not is_strict_int(fact["bit_width"]) or fact["bit_width"] <= 0):
                    errors.append(f"functions[{idx}].facts[{fidx}].bit_width invalid: {fact['bit_width']!r}")
                if "signed" in fact and not isinstance(fact["signed"], bool):
                    errors.append(f"functions[{idx}].facts[{fidx}].signed must be bool")
                total_facts += 1
                if isinstance(fn_file, str):
                    fact_count_by_file[fn_file] = fact_count_by_file.get(fn_file, 0) + 1

    # 4. Source SHA-256 & per-kernel proof-coverage binding against live files
    source_files = doc.get("source_files")
    sum_fns_checked = 0
    sum_goals_total = 0
    sum_goals_direct = 0
    sum_goals_proved_total = 0
    sum_z3_cross = 0
    sum_pco_fns = 0
    sum_pco_facts = 0
    if not isinstance(source_files, list) or not source_files:
        errors.append("missing non-empty source_files manifest")
        source_files = []
    else:
        bundle_hashes: dict[str, str] = {}
        for idx, rec in enumerate(source_files):
            if not isinstance(rec, dict):
                errors.append(f"source_files[{idx}] must be an object")
                continue
            bad_src_keys = sorted(set(rec.keys()) - ALLOWED_SOURCE_FILE_KEYS)
            if bad_src_keys:
                errors.append(f"source_files[{idx}] has disallowed key(s): {bad_src_keys}")
            rel = rec.get("path")
            digest = rec.get("sha256")
            if not is_safe_repo_rel_posix(rel):
                errors.append(f"source_files[{idx}].path invalid: {rel!r}")
                continue
            if rel in bundle_hashes:
                errors.append(f"duplicate source_files entry: {rel}")
                continue
            if not isinstance(digest, str) or not HEX64_RE.match(digest):
                errors.append(f"source_files[{idx}].sha256 invalid: {digest!r}")
                continue
            bundle_hashes[rel] = digest

            verdict = rec.get("verdict")
            if verdict not in VALID_VERDICTS:
                errors.append(f"source_files[{idx}].verdict invalid: {verdict!r}")
            fc = rec.get("functions_checked")
            gt = rec.get("goals_total")
            gd = rec.get("goals_proved_direct")
            gp = rec.get("goals_proved_total")
            zx = rec.get("z3_cross_verified")
            pf = rec.get("pco_functions")
            pfc = rec.get("pco_facts")
            if not all(is_strict_int(v) for v in (fc, gt, gd, gp, zx, pf, pfc)):
                errors.append(f"source_files[{idx}] contains non-integer metric field")
                continue
            if fc <= 0 or gt <= 0 or gd < 0 or zx < 0 or pf < 0 or pfc < 0:
                errors.append(f"source_files[{idx}] has out-of-range proof counts")
            if gp != gt or gd + zx != gp:
                errors.append(f"source_files[{idx}] inconsistent goal counts: direct={gd} cross={zx} total={gp}/{gt}")
            if verdict == "PROVED" and zx != 0:
                errors.append(f"source_files[{idx}] verdict=PROVED requires z3_cross_verified=0")
            if pf != fn_count_by_file.get(rel, 0) or pfc != fact_count_by_file.get(rel, 0):
                errors.append(
                    f"source_files[{idx}] ({rel}) pco counts ({pf} fns, {pfc} facts) do not match functions[] "
                    f"({fn_count_by_file.get(rel, 0)} fns, {fact_count_by_file.get(rel, 0)} facts)"
                )
            sum_fns_checked += fc
            sum_goals_total += gt
            sum_goals_direct += gd
            sum_goals_proved_total += gp
            sum_z3_cross += zx
            sum_pco_fns += pf
            sum_pco_facts += pfc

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
    if not isinstance(recorded_root_sha, str) or not HEX64_RE.match(recorded_root_sha):
        errors.append(f"missing or invalid source_root_sha256: {recorded_root_sha!r}")
    elif expected_root_sha and recorded_root_sha != expected_root_sha:
        errors.append(
            f"source_root_sha256 mismatch: bundle={recorded_root_sha[:16]} disk={expected_root_sha[:16]}"
        )

    # 5. Aggregate proof_coverage consistency with source_files[] and functions[]
    cov = doc.get("proof_coverage")
    if not isinstance(cov, dict):
        errors.append("missing proof_coverage object")
    else:
        for zero_field in (
            "goals_failed",
            "goals_infra_error",
            "goals_unknown",
            "goals_unsupported",
            "skipped_targets",
            "trusted_premise_count",
        ):
            val = cov.get(zero_field)
            if not is_strict_int(val) or val != 0:
                errors.append(f"proof_coverage.{zero_field} must be strict int 0, got {val!r}")
        for key, expected_val in (
            ("functions_verified", sum_fns_checked),
            ("goals_total", sum_goals_total),
            ("goals_proved_direct", sum_goals_direct),
            ("goals_proved_total", sum_goals_proved_total),
            ("z3_cross_verified", sum_z3_cross),
            ("kernels_total", len(source_files)),
            ("pco_functions_count", len(functions)),
            ("pco_facts_count", total_facts),
        ):
            val = cov.get(key)
            if not is_strict_int(val) or val != expected_val:
                errors.append(f"proof_coverage.{key}={val!r} != expected {expected_val}")
        if sum_goals_total <= 0 or sum_goals_proved_total != sum_goals_total:
            errors.append(f"incomplete proof coverage: proved={sum_goals_proved_total}/{sum_goals_total}")
        if total_facts <= 0 or sum_pco_fns != len(functions) or sum_pco_facts != total_facts:
            errors.append(f"inconsistent PCO fact totals: functions={len(functions)} facts={total_facts}")

    # 6. Tamper-evident bundle_digest check over ALL top-level fields
    expected_bundle_digest = compute_bundle_digest(doc)
    recorded_bundle_digest = doc.get("bundle_digest")
    if not isinstance(recorded_bundle_digest, str) or not HEX64_RE.match(recorded_bundle_digest):
        errors.append(f"missing or invalid bundle_digest: {recorded_bundle_digest!r}")
    elif recorded_bundle_digest != expected_bundle_digest:
        errors.append(
            f"bundle_digest mismatch (tampered facts bundle): "
            f"recorded={recorded_bundle_digest[:16]} computed={expected_bundle_digest[:16]}"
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
        "goals_proved_total": sum_goals_proved_total,
        "goals_total": sum_goals_total,
        "errors": errors,
    })
    return errors, summary


def verify_optimization_evidence_file(
    evidence_path: Path,
    binary_path: Path | None = None,
    min_elided: int = 0,
) -> tuple[list[str], dict[str, Any]]:
    errors: list[str] = []
    summary: dict[str, Any] = {
        "evidence": str(evidence_path),
        "ok": False,
    }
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

    for hex_field in ("artifact_digest", "code_epoch", "codegen_config_digest", "compiler_digest", "manifest_digest"):
        val = doc.get(hex_field)
        if isinstance(val, str) and not HEX64_RE.match(val):
            errors.append(f"evidence.{hex_field} must be 64-char hex digest, got {val!r}")

    for zero_field in (
        "duplicate_authorities",
        "orphan_removed_checks",
        "quarantined_authorities",
        "stale_authorities",
        "uncovered_authorized_removals",
        "uncovered_count",
    ):
        val = doc.get(zero_field)
        if not is_strict_int(val) or val != 0:
            errors.append(f"evidence.{zero_field} must be strict int 0, got {val!r}")

    removed = doc.get("removed_count")
    validated = doc.get("validated_count")
    reconciled = doc.get("reconciled")
    rows = doc.get("rows")
    if not all(is_strict_int(v) and v >= 0 for v in (removed, validated, reconciled)):
        errors.append(
            f"evidence counts must be non-negative strict ints: removed={removed!r} validated={validated!r} reconciled={reconciled!r}"
        )
    if not isinstance(rows, list):
        errors.append("evidence.rows must be a list")
    else:
        if all(is_strict_int(v) for v in (removed, validated, reconciled)):
            if not (removed == validated == reconciled == len(rows)):
                errors.append(
                    f"evidence reconciliation mismatch: removed={removed} validated={validated} reconciled={reconciled} rows={len(rows)}"
                )
            if removed < min_elided:
                errors.append(f"evidence removed_count={removed} < required min_elided={min_elided}")
        for ridx, row in enumerate(rows):
            if not isinstance(row, dict):
                errors.append(f"evidence.rows[{ridx}] must be an object")
                continue
            if row.get("tv_coverage") != "validated":
                errors.append(f"evidence.rows[{ridx}].tv_coverage must be 'validated', got {row.get('tv_coverage')!r}")
            vrd = row.get("validation_receipt_digest")
            if not isinstance(vrd, str) or not HEX64_RE.match(vrd):
                errors.append(f"evidence.rows[{ridx}].validation_receipt_digest invalid: {vrd!r}")
            for rfield in ("backend", "opt_kind"):
                if not isinstance(row.get(rfield), str) or not row.get(rfield):
                    errors.append(f"evidence.rows[{ridx}].{rfield} must be non-empty string")
            jkind = row.get("justification_kind")
            if jkind not in ("VerifiedVC", "RangeBCE", "CoroCert"):
                errors.append(f"evidence.rows[{ridx}].justification_kind invalid: {jkind!r}")
            elif jkind == "VerifiedVC":
                for vc_field in ("function_key", "site_key", "proof_vc_key", "entry_authority_digest"):
                    if not isinstance(row.get(vc_field), str) or not row.get(vc_field):
                        errors.append(f"evidence.rows[{ridx}].{vc_field} must be non-empty string for VerifiedVC")
            else:
                cd = row.get("cert_digest")
                if not isinstance(cd, str) or not HEX64_RE.match(cd):
                    errors.append(f"evidence.rows[{ridx}].cert_digest must be 64-char hex for {jkind}: {cd!r}")

    phase_digests = doc.get("phase_digests")
    if not isinstance(phase_digests, list) or not phase_digests:
        errors.append("evidence.phase_digests must be a non-empty list")
    else:
        for pidx, pd in enumerate(phase_digests):
            if not isinstance(pd, str) or not HEX64_RE.match(pd):
                errors.append(f"evidence.phase_digests[{pidx}] must be 64-char hex digest")
                break

    cov = doc.get("coverage")
    if not isinstance(cov, dict) or cov.get("structured_cbpir") != "validated":
        errors.append(f"evidence.coverage.structured_cbpir must be 'validated', got {cov!r}")

    # Cryptographically verify manifest_digest (BLAKE3-256 matching compiler/verify/proof_api.kova).
    rec_md = doc.get("manifest_digest")
    if isinstance(rec_md, str) and HEX64_RE.match(rec_md):
        without_md = {k: v for k, v in doc.items() if k != "manifest_digest"}
        canon = json.dumps(without_md, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        kf_schema = f"{len(OPT_EVIDENCE_SCHEMA_V1.encode('utf-8'))}:{OPT_EVIDENCE_SCHEMA_V1}"
        kf_canon = f"{len(canon.encode('utf-8'))}:{canon}"
        expected_md = blake3_hex((kf_schema + kf_canon).encode("utf-8"))
        if expected_md != rec_md:
            errors.append(f"manifest_digest mismatch: recorded={rec_md[:16]} computed={expected_md[:16]}")

    # Cryptographically verify artifact_digest against --binary when supplied.
    if binary_path is not None:
        if not binary_path.is_file():
            errors.append(f"associated binary not found: {binary_path}")
        elif binary_path.stat().st_size <= 0:
            errors.append(f"associated binary is empty: {binary_path}")
        else:
            rec_art = doc.get("artifact_digest")
            computed_art = blake3_file_hex(binary_path)
            if computed_art != rec_art:
                errors.append(
                    f"artifact_digest mismatch for {binary_path.name}: "
                    f"recorded={str(rec_art)[:16]} computed={computed_art[:16]}"
                )

    summary.update({
        "ok": len(errors) == 0,
        "schema": doc.get("schema"),
        "target_triple": doc.get("target_triple"),
        "build_id": doc.get("build_id"),
        "manifest_digest": doc.get("manifest_digest"),
        "artifact_digest": doc.get("artifact_digest"),
        "removed_count": removed,
        "validated_count": validated,
        "reconciled": reconciled,
        "phase_digests_count": len(phase_digests) if isinstance(phase_digests, list) else 0,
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
    parser.add_argument(
        "--rlimit",
        type=int,
        default=500000,
        help="Per-VC SMT resource limit passed to kova verify (0 = unlimited; default 500000 avoids Z3 OOM)",
    )
    parser.add_argument("--z3-timeout-s", type=int, default=60, help="Per-VC direct Z3 cross-check timeout in seconds")
    parser.add_argument("--jobs", type=int, default=1, help="Parallel kova verify kernel jobs (default 1; kova verify uses internal Z3 parallelism)")
    parser.add_argument("--verify", type=Path, default=None, help="Verify an existing verified_facts.json fail-closed")
    parser.add_argument("--verify-evidence", type=Path, default=None, help="Verify a .kova.opt-evidence.json manifest")
    parser.add_argument("--binary", type=Path, default=None, help="Compiled binary path for --verify-evidence")
    parser.add_argument(
        "--min-elided",
        type=int,
        default=0,
        help="Minimum required elided/validated PCO rows for --verify-evidence",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON summary to stdout")
    args = parser.parse_args(argv)

    root = args.root.expanduser().resolve()
    cores_dir = (args.cores_dir.expanduser() if args.cores_dir else root / DEFAULT_CORES_REL).resolve()

    if args.verify_evidence is not None:
        errors, summary = verify_optimization_evidence_file(
            args.verify_evidence.expanduser().resolve(),
            args.binary.expanduser().resolve() if args.binary else None,
            min_elided=args.min_elided,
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
            rlimit=args.rlimit,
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
