#!/usr/bin/env python3
"""Deterministic 6-lane KPGO training corpus and independent holdout harness.

Implements SDD-06 §6.5 (weighted training corpus) and §6.8 (independent holdout
suite with strict disk-verified content-digest disjointness), plus provenance
metadata generation and mass-normalized profile merging via ``kova pgo merge``
or ``llvm-profdata``.

Standard library only. Safe to invoke on macOS ARM64, Linux x86_64/aarch64
(glibc & musl), and Windows x64.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import random
try:
    import resource
except ImportError:  # pragma: no cover - Windows fallback
    resource = None  # type: ignore[assignment]
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TRAIN_SEED = 5301001
DEFAULT_HOLDOUT_SEED = 5301999
MAX_KPGO_WEIGHT = 1_000_000
MAX_U64 = (1 << 64) - 1
WEIGHT_TOLERANCE_PP = 0.10

# Exact 6 representative compiler workload lanes from SDD-06 §6.5.
TRAINING_LANES: tuple[tuple[str, int, str], ...] = (
    ("stage1", 25, "Stage-1 self-link / compiler check / CBPIR emission"),
    ("b10_cold", 20, "Fresh monorepo cold builds (20/100/500 packages)"),
    ("b10_edits", 20, "Primed incremental leaf/root/no-op/worktree edits"),
    ("daemon", 15, "Foreground daemon check/build/cancel-supersede/shutdown"),
    ("direct", 10, "Direct native backend run/test/edit-to-entry cycles"),
    ("generics_verify", 10, "Generics, derives, ownership, and verify proofs"),
)
REQUIRED_LANE_IDS: tuple[str, ...] = tuple(lane_id for lane_id, _, _ in TRAINING_LANES)
TARGET_LANE_WEIGHTS: dict[str, int] = {lane_id: weight for lane_id, weight, _ in TRAINING_LANES}

# Exact 8 independent holdout workloads from SDD-06 §6.8.
HOLDOUT_WORKLOADS: tuple[tuple[str, str, str], ...] = (
    ("H1", "self_host_alt_layout", "Compiler-like build with separate cache/CGU/layout"),
    ("H2", "b10_cold_35", "B10 35-package cold build"),
    ("H3", "b10_edit_200", "B10 200-package incremental edit sequence"),
    ("H4", "b10_alt_500", "B10 500-package alternate edit topology"),
    ("H5", "daemon_query_only", "Daemon query-only session on separate workspace"),
    ("H6", "daemon_mixed_edit", "Daemon mixed edit, cancellation, and rehydration"),
    ("H7", "direct_programs", "Independent Direct run and test programs"),
    ("H8", "generics_macros_proof", "Independent generics, derive, and proof corpus"),
)

_B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
if str(_B10_DIR) not in sys.path and _B10_DIR.is_dir():
    sys.path.insert(0, str(_B10_DIR))
try:
    import generators as _b10_gen  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - standalone fallback
    _b10_gen = None


@dataclass(frozen=True)
class FixtureFile:
    relpath: str
    content: str
    sha256: str


@dataclass(frozen=True)
class WeightPlan:
    weights: dict[str, int]
    effective_pct: dict[str, float]
    max_error_pp: float
    within_tolerance: bool
    multiplier: float


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_hex64(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdefABCDEF" for c in value)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def detect_git_sha(repo_root: Path = REPO_ROOT) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        sha = proc.stdout.strip().lower()
        if proc.returncode == 0 and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
            return sha
    except OSError:
        pass
    return "unknown"


def detect_linux_libc() -> str:
    """Detect whether a Linux host uses musl or glibc."""
    if os.environ.get("KOVA_MUSL_SYSROOT") or os.environ.get("KOVA_STATIC_TOOLCHAIN") == "1":
        return "musl"
    try:
        proc = subprocess.run(
            ["ldd", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        combined = f"{proc.stdout} {proc.stderr}".lower()
        if "musl" in combined:
            return "musl"
    except OSError:
        pass
    try:
        libc_name, _ = platform.libc_ver()
        if "musl" in libc_name.lower():
            return "musl"
    except Exception:
        pass
    return "gnu"


def detect_target_triple(override: str | None = None) -> str:
    if override and override.strip():
        return override.strip()
    machine = platform.machine().lower()
    arch = {
        "arm64": "aarch64",
        "aarch64": "aarch64",
        "amd64": "x86_64",
        "x86_64": "x86_64",
    }.get(machine, machine or "unknown")
    system = platform.system().lower()
    if system == "darwin":
        return f"{arch}-apple-darwin"
    if system == "linux":
        return f"{arch}-unknown-linux-{detect_linux_libc()}"
    if system == "windows":
        return f"{arch}-pc-windows-msvc"
    return f"{arch}-unknown-{system or 'unknown'}"


def detect_llvm_major(llvm_profdata: Path | None = None, override: str | None = None) -> str:
    if override and override.strip():
        return override.strip()
    candidates: list[str] = []
    if llvm_profdata is not None:
        candidates.append(str(llvm_profdata))
    for tool in ("llvm-config", "clang", "llvm-profdata"):
        found = shutil.which(tool)
        if found:
            candidates.append(found)
    for cmd in candidates:
        try:
            proc = subprocess.run(
                [cmd, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            text = (proc.stdout + " " + proc.stderr).strip()
            for token in text.replace("(", " ").replace(")", " ").split():
                parts = token.split(".")
                if parts and parts[0].isdigit() and int(parts[0]) >= 10:
                    return parts[0]
        except OSError:
            continue
    return "unknown"


def _make_fixture(relpath: str, content: str) -> FixtureFile:
    normalized = content.replace("\r\n", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    return FixtureFile(relpath=relpath, content=normalized, sha256=sha256_text(normalized))


def _fallback_b10_graph(count: int) -> tuple[list[int], ...]:
    graph: list[list[int]] = []
    for idx in range(count):
        if idx == 0:
            graph.append([])
            continue
        deps = [(idx - 1) // 2]
        if idx % 5 == 0 and idx > 2:
            deps.append(idx - 2)
        if idx % 7 == 0 and idx > 3:
            deps.append(idx - 3)
        graph.append(sorted(set(deps)))
    return tuple(graph)


def _render_b10_files(prefix: str, pkg_count: int, salt: str, seed: int) -> list[FixtureFile]:
    rng = random.Random(seed)
    graph = _b10_gen.package_graph(pkg_count) if _b10_gen is not None else _fallback_b10_graph(pkg_count)
    leaves = _b10_gen.leaf_packages(graph) if _b10_gen is not None else [
        i for i in range(pkg_count) if all(i not in deps for deps in graph)
    ]
    files: list[FixtureFile] = []
    mod_name = f"{salt}_mono_{pkg_count}_{rng.randint(1000, 9999)}"
    files.append(_make_fixture(
        f"{prefix}/mod.kova",
        f'Mod {{\n    name: "{mod_name}",\n    version: "0.1.0",\n'
        f'    kova: "0.2.0",\n    paths: ["src", "mod.kova"],\n'
        f'    capabilities: [],\n}}\n',
    ))
    for idx, deps in enumerate(graph):
        imports = "\n".join(f"import {salt}_{d:03d}" for d in deps)
        if imports:
            imports += "\n\n"
        dep_sum = " + ".join(f"{salt}_{d:03d}.f{d:03d}_val(x)" for d in deps)
        body = f"x + {idx + 1} + ({dep_sum})" if dep_sum else f"x + {idx + 1} + {rng.randint(1, 97)}"
        pkg_src = (
            f"// {salt} seed={seed} pkg={idx}\n"
            f"package {salt}.{salt}_{idx:03d}\n\n"
            f"{imports}"
            f"pub struct S{idx:03d}Box {{\n    pub val: i64,\n    pub tag: i64,\n}}\n\n"
            f"pub fn f{idx:03d}_val(x: i64) -> i64 {{\n    return {body}\n}}\n\n"
            f"pub fn f{idx:03d}_leaf(x: i64) -> i64 {{\n    return 3\n}}\n"
        )
        files.append(_make_fixture(f"{prefix}/src/{salt}_{idx:03d}/{salt}_{idx:03d}.kova", pkg_src))
    leaf_calls = "\n".join(
        f"    acc = acc + {salt}_{leaf:03d}.f{leaf:03d}_val(acc % 17) + {salt}_{leaf:03d}.f{leaf:03d}_leaf(acc)"
        for leaf in leaves
    )
    main_imports = "\n".join(f"import {salt}_{leaf:03d}" for leaf in leaves)
    files.append(_make_fixture(
        f"{prefix}/src/main.kova",
        f"// {salt} main seed={seed}\n"
        f"{main_imports}\n\n"
        f"fn main() {{\n    let mut acc: i64 = 1\n{leaf_calls}\n    assert(acc != 0)\n}}\n",
    ))
    return files


def _render_stage1_like_files(prefix: str, salt: str, seed: int, count: int = 3) -> list[FixtureFile]:
    rng = random.Random(seed)
    files: list[FixtureFile] = []
    for i in range(count):
        k = rng.randint(10, 999)
        files.append(_make_fixture(
            f"{prefix}/{salt}_unit_{i}.kova",
            f"// {salt} compiler-ir unit {i} seed={seed}\n"
            f"pub struct {salt.title()}Node{i} {{\n"
            f"    pub id: i64,\n"
            f"    pub kind: i64,\n"
            f"    pub weight: i64,\n"
            f"}}\n\n"
            f"pub fn {salt}_fold_{i}(n: i64) -> i64 {{\n"
            f"    let mut acc: i64 = {k}\n"
            f"    for j in 0..n {{\n"
            f"        let node = {salt.title()}Node{i} {{ id: j, kind: j % 4, weight: j + {i + 1} }}\n"
            f"        if node.kind == 0 {{ acc = acc + node.weight }}\n"
            f"        else if node.kind == 1 {{ acc = acc ^ (node.id + {k}) }}\n"
            f"        else {{ acc = acc + node.id * 3 }}\n"
            f"    }}\n"
            f"    return acc\n"
            f"}}\n\n"
            f"fn main() {{\n"
            f"    assert({salt}_fold_{i}(16) != 0)\n"
            f"}}\n",
        ))
    return files


def _render_direct_files(prefix: str, salt: str, seed: int, count: int = 2) -> list[FixtureFile]:
    rng = random.Random(seed)
    files: list[FixtureFile] = []
    for i in range(count):
        k = rng.randint(2, 29)
        files.append(_make_fixture(
            f"{prefix}/{salt}_direct_{i}.kova",
            f"// {salt} direct-native fixture {i} seed={seed}\n"
            f"fn {salt}_step_{i}(x: i64) -> i64 {{\n"
            f"    let mut v: i64 = x + {k}\n"
            f"    if v % 2 == 0 {{ v = v + {i + 5} }} else {{ v = v + {i + 7} }}\n"
            f"    return v\n"
            f"}}\n\n"
            f"fn main() {{\n"
            f"    let mut total: i64 = 0\n"
            f"    for i in 0..12 {{\n"
            f"        total = total + {salt}_step_{i}(i)\n"
            f"    }}\n"
            f"    assert(total > 0)\n"
            f"}}\n",
        ))
    return files


def _render_generics_verify_files(prefix: str, salt: str, seed: int) -> list[FixtureFile]:
    rng = random.Random(seed)
    k = rng.randint(3, 97)
    return [
        _make_fixture(
            f"{prefix}/{salt}_generics.kova",
            f"// {salt} generic specialization seed={seed}\n"
            f"pub struct {salt.title()}Pair[T] {{\n    pub left: T,\n    pub right: T,\n}}\n\n"
            f"fn {salt}_pick[T](p: {salt.title()}Pair[T], first: bool) -> T {{\n"
            f"    if first {{ return p.left }}\n"
            f"    return p.right\n"
            f"}}\n\n"
            f"fn main() {{\n"
            f"    let pi = {salt.title()}Pair[i64] {{ left: {k}, right: {k + 1} }}\n"
            f"    assert({salt}_pick(pi, true) == {k})\n"
            f"    assert({salt}_pick(pi, false) == {k + 1})\n"
            f"}}\n",
        ),
        _make_fixture(
            f"{prefix}/{salt}_enum_match.kova",
            f"// {salt} enum/struct fixture seed={seed}\n"
            f"pub enum {salt.title()}Tag {{\n    Zero,\n    One,\n    Many,\n}}\n\n"
            f"fn {salt}_score(tag: {salt.title()}Tag, base: i64) -> i64 {{\n"
            f"    match tag {{\n"
            f"        {salt.title()}Tag.Zero => return base,\n"
            f"        {salt.title()}Tag.One => return base + {k},\n"
            f"        {salt.title()}Tag.Many => return base + {k * 2},\n"
            f"    }}\n"
            f"}}\n\n"
            f"fn main() {{\n"
            f"    assert({salt}_score({salt.title()}Tag.One, 1) == {k + 1})\n"
            f"}}\n",
        ),
        _make_fixture(
            f"{prefix}/{salt}_verify.kova",
            f"// {salt} formal verify fixture seed={seed}\n"
            f"@requires(x >= 0 && x < 1000)\n"
            f"@ensures(result >= {k})\n"
            f"pub fn {salt}_bounded_add(x: i64) -> i64 {{\n"
            f"    return x + {k}\n"
            f"}}\n\n"
            f"fn main() {{\n"
            f"    assert({salt}_bounded_add(5) == {k + 5})\n"
            f"}}\n",
        ),
    ]


def generate_training_fixtures(seed: int = DEFAULT_TRAIN_SEED, *, smoke: bool = False) -> dict[str, list[FixtureFile]]:
    b10_cold_pkgs = 10 if smoke else 20
    b10_edit_pkgs = 10 if smoke else 20
    return {
        "stage1": _render_stage1_like_files("train/stage1", "trn_s1", seed + 1, count=2 if smoke else 4),
        "b10_cold": _render_b10_files("train/b10_cold", b10_cold_pkgs, "trncold", seed + 2),
        "b10_edits": _render_b10_files("train/b10_edits", b10_edit_pkgs, "trnedit", seed + 3),
        "daemon": _render_stage1_like_files("train/daemon", "trn_dmn", seed + 4, count=2 if smoke else 4),
        "direct": _render_direct_files("train/direct", "trn_dir", seed + 5, count=1 if smoke else 4),
        "generics_verify": _render_generics_verify_files("train/generics_verify", "trn_gv", seed + 6),
    }


def generate_holdout_fixtures(seed: int = DEFAULT_HOLDOUT_SEED, *, smoke: bool = False) -> dict[str, list[FixtureFile]]:
    return {
        "H1": _render_stage1_like_files("holdout/H1", "hld_s1", seed + 11, count=2 if smoke else 4),
        "H2": _render_b10_files("holdout/H2", 8 if smoke else 35, "hldc", seed + 12),
        "H3": _render_b10_files("holdout/H3", 12 if smoke else 200, "hlde", seed + 13),
        "H4": _render_b10_files("holdout/H4", 14 if smoke else 500, "hlda", seed + 14),
        "H5": _render_stage1_like_files("holdout/H5", "hld_dq", seed + 15, count=2 if smoke else 3),
        "H6": _render_stage1_like_files("holdout/H6", "hld_de", seed + 16, count=2 if smoke else 3),
        "H7": _render_direct_files("holdout/H7", "hld_dir", seed + 17, count=2 if smoke else 4),
        "H8": _render_generics_verify_files("holdout/H8", "hld_gv", seed + 18),
    }


def _build_manifest(
    *,
    split: str,
    seed: int,
    fixture_map: Mapping[str, list[FixtureFile]],
    meta_rows: Sequence[tuple[str, ...]],
) -> dict[str, Any]:
    all_digests: list[str] = []
    entries: list[dict[str, Any]] = []
    for row in meta_rows:
        lane_id = row[0]
        fixtures = fixture_map[lane_id]
        digests = sorted(f.sha256 for f in fixtures)
        all_digests.extend(digests)
        entry: dict[str, Any] = {
            "id": lane_id,
            "file_count": len(fixtures),
            "files": [{"relpath": f.relpath, "sha256": f.sha256} for f in fixtures],
            "lane_digest": sha256_text("\n".join(f"{f.relpath}:{f.sha256}" for f in fixtures)),
        }
        if split == "train":
            entry["weight"] = int(row[1])
            entry["description"] = row[2]
        else:
            entry["name"] = row[1]
            entry["description"] = row[2]
        entries.append(entry)
    manifest_body = {
        "schema": 1,
        "split": split,
        "seed": seed,
        "workloads": entries,
        "content_digests": sorted(set(all_digests)),
    }
    manifest_body["corpus_digest"] = sha256_text(json.dumps(manifest_body, sort_keys=True))
    return manifest_body


def generate_manifests(
    train_seed: int = DEFAULT_TRAIN_SEED,
    holdout_seed: int = DEFAULT_HOLDOUT_SEED,
    *,
    smoke: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[FixtureFile]], dict[str, list[FixtureFile]]]:
    train_fx = generate_training_fixtures(train_seed, smoke=smoke)
    holdout_fx = generate_holdout_fixtures(holdout_seed, smoke=smoke)
    train_manifest = _build_manifest(split="train", seed=train_seed, fixture_map=train_fx, meta_rows=TRAINING_LANES)
    holdout_manifest = _build_manifest(split="holdout", seed=holdout_seed, fixture_map=holdout_fx, meta_rows=HOLDOUT_WORKLOADS)
    verify_disjointness(train_manifest, holdout_manifest)
    return train_manifest, holdout_manifest, train_fx, holdout_fx


def collect_manifest_disk_digests(manifest: Mapping[str, Any], root_dir: Path) -> tuple[set[str], set[str]]:
    """Canonicalize every manifest path and recompute its SHA-256 directly from disk."""
    real_root = Path(os.path.realpath(str(root_dir)))
    disk_digests: set[str] = set()
    real_paths: set[str] = set()
    for workload in manifest.get("workloads", ()):
        for entry in workload.get("files", ()):
            rel = str(entry.get("relpath", ""))
            expected_sha = str(entry.get("sha256", "")).lower()
            candidate = Path(os.path.realpath(str(real_root / rel)))
            try:
                candidate.relative_to(real_root)
            except ValueError as err:
                raise ValueError(f"manifest path escapes root {real_root}: {rel}") from err
            if not candidate.is_file():
                raise ValueError(f"manifest fixture missing on disk: {candidate}")
            actual_sha = sha256_file(candidate)
            if expected_sha and actual_sha != expected_sha:
                raise ValueError(
                    f"on-disk SHA-256 drift for {rel}: manifest={expected_sha} disk={actual_sha}"
                )
            disk_digests.add(actual_sha)
            real_paths.add(str(candidate))
    return disk_digests, real_paths


def verify_disjointness(
    train_manifest: Mapping[str, Any],
    holdout_manifest: Mapping[str, Any],
    *,
    train_root: Path | None = None,
    holdout_root: Path | None = None,
) -> None:
    """Fail closed if training and holdout share any content digest or real path.

    When ``train_root`` / ``holdout_root`` are provided, recomputes SHA-256
    digests directly from disk and canonicalizes paths with ``os.path.realpath``.
    """
    if train_root is not None:
        train_digests, train_paths = collect_manifest_disk_digests(train_manifest, train_root)
    else:
        train_digests = set(train_manifest.get("content_digests", ()))
        train_paths = {
            f["relpath"] for w in train_manifest.get("workloads", ()) for f in w.get("files", ())
        }

    if holdout_root is not None:
        holdout_digests, holdout_paths = collect_manifest_disk_digests(holdout_manifest, holdout_root)
    else:
        holdout_digests = set(holdout_manifest.get("content_digests", ()))
        holdout_paths = {
            f["relpath"] for w in holdout_manifest.get("workloads", ()) for f in w.get("files", ())
        }

    overlap_digests = sorted(train_digests & holdout_digests)
    if overlap_digests:
        raise ValueError(f"training and holdout content digests overlap: {overlap_digests[:5]}")
    overlap_paths = sorted(train_paths & holdout_paths)
    if overlap_paths:
        raise ValueError(f"training and holdout relative paths overlap: {overlap_paths[:5]}")


def compute_lane_weights(
    target_weights: Mapping[str, int],
    entry_masses: Mapping[str, int],
    *,
    tolerance_pp: float = WEIGHT_TOLERANCE_PP,
) -> WeightPlan:
    """Compute integer weights in 1..1_000_000 normalizing lane entry masses (SDD-06 §6.5)."""
    if not target_weights or set(target_weights) != set(entry_masses):
        raise ValueError("target_weights and entry_masses must have identical nonempty keys")
    total_w = sum(target_weights.values())
    if total_w <= 0:
        raise ValueError("target weights must sum to a positive value")
    ratios: dict[str, float] = {}
    for lane, w in target_weights.items():
        m = entry_masses[lane]
        if w <= 0 or m <= 0:
            raise ValueError(f"lane {lane!r} requires positive weight and entry mass (got w={w}, M={m})")
        ratios[lane] = w / m
    max_ratio = max(ratios.values())
    k = MAX_KPGO_WEIGHT / max_ratio
    while k > 0.0:
        scaled = {lane: max(1, min(MAX_KPGO_WEIGHT, int(round(k * ratios[lane])))) for lane in target_weights}
        if sum(scaled[lane] * entry_masses[lane] for lane in target_weights) <= MAX_U64:
            break
        k *= 0.5
    else:
        raise ValueError("unable to find overflow-safe KPGO normalization multiplier")

    total_effective = sum(scaled[lane] * entry_masses[lane] for lane in target_weights)
    effective_pct: dict[str, float] = {}
    max_err = 0.0
    for lane, w in target_weights.items():
        desired_pct = 100.0 * w / total_w
        actual_pct = 100.0 * (scaled[lane] * entry_masses[lane]) / total_effective
        effective_pct[lane] = round(actual_pct, 4)
        max_err = max(max_err, abs(actual_pct - desired_pct))
    return WeightPlan(
        weights=scaled,
        effective_pct=effective_pct,
        max_error_pp=round(max_err, 4),
        within_tolerance=max_err <= tolerance_pp,
        multiplier=k,
    )


def validate_provenance(
    prov: Mapping[str, Any],
    *,
    profile_path: Path | None = None,
    min_hot_mass_pct: int = 90,
    required_lanes: Sequence[str] | None = REQUIRED_LANE_IDS,
    require_profile_hash: bool = True,
    require_hot_mass: bool = True,
) -> tuple[bool, list[str]]:
    """Validate kpgo_provenance.json strictly (fail-closed)."""
    errors: list[str] = []
    if prov.get("schema") != 2:
        errors.append(f"unsupported provenance schema: {prov.get('schema')!r} (expected 2)")
    git_sha = prov.get("compiler_git_sha") or prov.get("source_sha")
    if not isinstance(git_sha, str) or not git_sha.strip() or git_sha == "unknown":
        errors.append("missing or unknown compiler_git_sha")
    triple = prov.get("target_triple") or prov.get("target")
    if not isinstance(triple, str) or not triple.strip():
        errors.append("missing target_triple")
    if "llvm_major" not in prov or not str(prov.get("llvm_major", "")).strip():
        errors.append("missing llvm_major")

    lanes = prov.get("training_lane_manifest")
    if not isinstance(lanes, list) or not lanes:
        errors.append("training_lane_manifest must be a nonempty list")
    else:
        by_id: dict[str, Mapping[str, Any]] = {}
        for item in lanes:
            if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                by_id[item["id"]] = item
        if required_lanes:
            missing = sorted(set(required_lanes) - set(by_id.keys()))
            if missing:
                errors.append(f"missing training lanes in provenance: {missing}")
            failed = sorted(lid for lid in required_lanes if lid in by_id and by_id[lid].get("status") != "ok")
            if failed:
                errors.append(f"non-ok training lanes in provenance: {failed}")

    if prov.get("complete") is not True:
        errors.append("provenance complete flag is not true")
    if prov.get("profile_partial") is True:
        errors.append("profile is marked partial")

    prof_sha = str(prov.get("profile_sha256", "")).strip().lower()
    if require_profile_hash:
        if not is_hex64(prof_sha):
            errors.append("invalid or missing profile_sha256")
        if profile_path is not None:
            if not profile_path.is_file():
                errors.append(f"profile file missing: {profile_path}")
            else:
                actual_sha = sha256_file(profile_path)
                if actual_sha != prof_sha:
                    errors.append(f"profile SHA-256 mismatch: expected {prof_sha}, got {actual_sha}")

    if require_hot_mass or ("hot_mass_total" in prov or "hot_mass_matched" in prov):
        matched = prov.get("hot_mass_matched")
        total = prov.get("hot_mass_total")
        if not _is_strict_int(matched) or not _is_strict_int(total):
            errors.append("missing or non-integer hot_mass_matched/hot_mass_total counters")
        elif total <= 0 or matched <= 0 or matched > total:
            errors.append(f"invalid hot_mass counters: matched={matched} total={total} (require 0 < matched <= total)")
        elif 100 * matched < min_hot_mass_pct * total:
            pct = 100.0 * matched / total
            errors.append(f"hot mass match {pct:.2f}% below required {min_hot_mass_pct}%")

        matched_fns = prov.get("matched_functions")
        matched_edges = prov.get("matched_edges")
        if require_hot_mass:
            if not _is_strict_int(matched_fns) or matched_fns <= 0:
                errors.append(f"missing or non-positive matched_functions: {matched_fns!r}")
            if not _is_strict_int(matched_edges) or matched_edges <= 0:
                errors.append(f"missing or non-positive matched_edges: {matched_edges!r}")

        if "profile_partial" not in prov and require_hot_mass:
            errors.append("missing explicit profile_partial=false flag")

        lost = prov.get("lost_entry_mass")
        if require_hot_mass and not _is_strict_int(lost):
            errors.append(f"missing lost_entry_mass counter: {lost!r}")
        elif lost is not None and (not _is_strict_int(lost) or lost != 0):
            errors.append(f"non-zero lost_entry_mass: {lost!r}")

    return len(errors) == 0, errors


def _write_fixtures(out_dir: Path, fixture_map: Mapping[str, list[FixtureFile]]) -> None:
    for fixtures in fixture_map.values():
        for fx in fixtures:
            target = out_dir / fx.relpath
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(fx.content, encoding="utf-8")


def _peak_rss_kb(rusage_obj: Any | None = None) -> int:
    if resource is None:
        return 0
    obj = rusage_obj if rusage_obj is not None else resource.getrusage(resource.RUSAGE_CHILDREN)
    raw = int(obj.ru_maxrss)
    return raw // 1024 if sys.platform == "darwin" else raw


def _run_cmd(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    timeout: float = 120.0,
    expected_profile: Path | None = None,
) -> dict[str, Any]:
    if expected_profile is not None:
        expected_profile.parent.mkdir(parents=True, exist_ok=True)
        if expected_profile.exists():
            expected_profile.unlink()
    start_ns = time.perf_counter_ns()
    proc = subprocess.run(
        list(cmd),
        env=dict(env),
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
    rc = proc.returncode
    prof_info: dict[str, Any] | None = None
    stderr_tail = proc.stderr[-400:] if proc.stderr else ""
    if expected_profile is not None:
        exists = expected_profile.is_file()
        size = expected_profile.stat().st_size if exists else 0
        if rc == 0 and (not exists or size <= 0):
            rc = 1
            stderr_tail = (stderr_tail + f"\nmissing or empty KOVA_PGO_OUT export: {expected_profile}").strip()
        prof_info = {
            "path": str(expected_profile),
            "bytes": size,
            "sha256": sha256_file(expected_profile) if exists and size > 0 else "",
        }
    record: dict[str, Any] = {
        "cmd": list(cmd),
        "returncode": rc,
        "elapsed_ms": round(elapsed_ms, 3),
        "stdout_tail": proc.stdout[-400:] if proc.stdout else "",
        "stderr_tail": stderr_tail,
    }
    if prof_info is not None:
        record["raw_profile"] = prof_info
    return record


def _short_socket_dir() -> Path:
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return Path(tempfile.mkdtemp(prefix="kpd-", dir=str(base)))


def _extract_daemon_pid(status_stdout: str) -> int | None:
    try:
        payload = json.loads(status_stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, Mapping):
        return None
    for key in ("pid", "daemon_pid", "server_pid"):
        val = payload.get(key)
        if _is_strict_int(val) and val > 0:
            return val
    return None


def _run_lane(
    lane_id: str,
    weight: int,
    description: str,
    *,
    kova: Path,
    trainer: Path | None,
    work_root: Path,
    cache_root: Path,
    smoke: bool,
) -> dict[str, Any]:
    active = trainer if trainer is not None else kova
    lane_dir = work_root / "train" / lane_id
    lane_cache = cache_root / lane_id
    lane_cache.mkdir(parents=True, exist_ok=True)
    raw_dir = work_root / "raw" / lane_id
    raw_dir.mkdir(parents=True, exist_ok=True)

    base_env = os.environ.copy()
    base_env["KOVA_DAEMON"] = "0"
    base_env["KOVA_GLOBAL_CACHE_DIR"] = str(lane_cache)
    base_env["KEEL_GLOBAL_CACHE_DIR"] = str(lane_cache)
    base_env.pop("KOVA_PGO_OUT", None)

    inv_counter = 0

    def next_inv_env(*, instrumented: bool = True) -> tuple[dict[str, str], Path | None]:
        nonlocal inv_counter
        env = dict(base_env)
        if trainer is not None and instrumented:
            inv_counter += 1
            out_path = raw_dir / f"inv_{inv_counter:04d}.kpgo"
            env["KOVA_PGO_OUT"] = str(out_path)
            return env, out_path
        env.pop("KOVA_PGO_OUT", None)
        return env, None

    commands: list[dict[str, Any]] = []
    daemon_export: dict[str, Any] = {}
    t0 = time.perf_counter_ns()
    rss_before = _peak_rss_kb()

    if lane_id == "stage1":
        files = sorted(lane_dir.glob("*.kova"))
        for idx, src in enumerate(files):
            env, prof = next_inv_env()
            commands.append(_run_cmd([str(active), "check", "--syntax-only", str(src)], env=env, expected_profile=prof))
            env, prof = next_inv_env()
            cbpir_out = raw_dir / f"stage1_{idx}.cbpir"
            obj_out = raw_dir / f"stage1_{idx}.o"
            commands.append(_run_cmd(
                [str(active), "build", str(src), "--emit-obj", "--emit-cbpir", str(cbpir_out), "-o", str(obj_out)],
                env=env,
                expected_profile=prof,
            ))

    elif lane_id == "b10_cold":
        env, prof = next_inv_env()
        env["KOVA_NO_CACHE"] = "1"
        commands.append(_run_cmd(
            [str(active), "check", str(lane_dir / "src" / "main.kova"), "--global-cache-dir", str(lane_cache)],
            env=env, cwd=lane_dir, expected_profile=prof,
        ))
        env, prof = next_inv_env()
        env["KOVA_NO_CACHE"] = "1"
        out_bin = raw_dir / ("b10_cold.exe" if sys.platform == "win32" else "b10_cold")
        commands.append(_run_cmd(
            [str(active), "build", str(lane_dir / "src" / "main.kova"), "--global-cache-dir", str(lane_cache), "-o", str(out_bin)],
            env=env, cwd=lane_dir, expected_profile=prof,
        ))

    elif lane_id == "b10_edits":
        main_src = lane_dir / "src" / "main.kova"
        env, prof = next_inv_env()
        commands.append(_run_cmd(
            [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
            env=env, cwd=lane_dir, expected_profile=prof,
        ))
        env, prof = next_inv_env()
        commands.append(_run_cmd(
            [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
            env=env, cwd=lane_dir, expected_profile=prof,
        ))
        leaf_files = sorted((lane_dir / "src").glob("*/*.kova"))
        if leaf_files:
            leaf_path = leaf_files[-1]
            orig = leaf_path.read_text(encoding="utf-8")
            edited = orig.replace("    return 3\n", "    return 5\n", 1)
            leaf_path.write_text(edited, encoding="utf-8")
            try:
                env, prof = next_inv_env()
                commands.append(_run_cmd(
                    [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
                    env=env, cwd=lane_dir, expected_profile=prof,
                ))
            finally:
                leaf_path.write_text(orig, encoding="utf-8")

    elif lane_id == "daemon":
        sock_dir = _short_socket_dir()
        sock_path = sock_dir / "k.sock"
        daemon_env, daemon_prof = next_inv_env(instrumented=(trainer is not None))
        daemon_env["KOVA_DAEMON_SOCK"] = str(sock_path)
        daemon_env["KOVA_DAEMON_IDLE_SECS"] = "0"
        daemon_env["KOVA_CGU_JOBS"] = "2"
        daemon_env["KOVA_DAEMON_ALLOW_REPLACE"] = "0"
        if daemon_prof is not None and daemon_prof.exists():
            daemon_prof.unlink()

        daemon_proc: subprocess.Popen[str] | None = None
        clean_shutdown = False
        pid_verified = False
        reported_pid: int | None = None
        try:
            daemon_proc = subprocess.Popen(
                [str(active), "daemon", "serve", "--socket", str(sock_path), "--idle-secs", "0"],
                env=daemon_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            ready = False
            deadline = time.monotonic() + 10.0
            status_env = dict(base_env)
            status_env["KOVA_DAEMON_SOCK"] = str(sock_path)
            while time.monotonic() < deadline:
                if daemon_proc.poll() is not None:
                    break
                st = subprocess.run(
                    [str(kova), "daemon", "status", "--socket", str(sock_path), "--json"],
                    env=status_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if st.returncode == 0 and sock_path.exists():
                    reported_pid = _extract_daemon_pid(st.stdout)
                    if reported_pid is None or reported_pid != daemon_proc.pid:
                        commands.append({
                            "cmd": ["daemon", "status", "pid-check"],
                            "returncode": 1,
                            "elapsed_ms": 0.0,
                            "stderr_tail": f"daemon PID missing or mismatch: launched={daemon_proc.pid} status={reported_pid}",
                        })
                        break
                    pid_verified = True
                    ready = True
                    commands.append({
                        "cmd": ["daemon", "status"],
                        "returncode": 0,
                        "elapsed_ms": 0.0,
                        "launched_pid": daemon_proc.pid,
                        "reported_pid": reported_pid,
                    })
                    break
                time.sleep(0.05)

            if not ready:
                commands.append({
                    "cmd": [str(active), "daemon", "serve", "--socket", str(sock_path)],
                    "returncode": 1,
                    "elapsed_ms": 0.0,
                    "stderr_tail": "daemon did not become ready with matching PID",
                })
            else:
                client_env = dict(base_env)
                client_env["KOVA_DAEMON"] = "1"
                client_env["KOVA_DAEMON_STRICT"] = "1"
                client_env["KOVA_DAEMON_ALLOW_REPLACE"] = "0"
                client_env["KOVA_DAEMON_SOCK"] = str(sock_path)
                client_env.pop("KOVA_PGO_OUT", None)
                files = sorted(lane_dir.glob("*.kova"))
                reps = 2 if smoke else 20
                for idx in range(reps):
                    if daemon_proc.poll() is not None:
                        commands.append({
                            "cmd": ["daemon", "liveness"],
                            "returncode": 1,
                            "elapsed_ms": 0.0,
                            "stderr_tail": f"daemon exited unexpectedly with rc={daemon_proc.returncode}",
                        })
                        break
                    src = files[idx % len(files)]
                    commands.append(_run_cmd([str(kova), "check", str(src)], env=client_env))
                # Confirm the exact same daemon PID is still serving before shutdown.
                post_st = subprocess.run(
                    [str(kova), "daemon", "status", "--socket", str(sock_path), "--json"],
                    env=status_env, capture_output=True, text=True, timeout=5, check=False,
                )
                post_pid = _extract_daemon_pid(post_st.stdout) if post_st.returncode == 0 else None
                if daemon_proc.poll() is not None or post_pid != daemon_proc.pid:
                    pid_verified = False
                    commands.append({
                        "cmd": ["daemon", "status", "post-pid-check"],
                        "returncode": 1,
                        "elapsed_ms": 0.0,
                        "stderr_tail": f"daemon PID changed or exited before shutdown: launched={daemon_proc.pid} post={post_pid}",
                    })
                stop_res = _run_cmd(
                    [str(kova), "daemon", "stop", "--socket", str(sock_path), "--json"],
                    env=status_env,
                )
                commands.append(stop_res)
                try:
                    rc = daemon_proc.wait(timeout=10.0)
                    clean_shutdown = (rc == 0) and (stop_res["returncode"] == 0)
                    if not clean_shutdown:
                        commands.append({
                            "cmd": ["daemon", "shutdown"],
                            "returncode": 1,
                            "elapsed_ms": 0.0,
                            "stderr_tail": f"daemon exited non-cleanly: rc={rc} stop_rc={stop_res['returncode']}",
                        })
                except subprocess.TimeoutExpired:
                    daemon_proc.terminate()
                    try:
                        daemon_proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        daemon_proc.kill()
                        daemon_proc.wait(timeout=5.0)
                    commands.append({
                        "cmd": ["daemon", "shutdown"],
                        "returncode": 1,
                        "elapsed_ms": 0.0,
                        "stderr_tail": "daemon did not exit cleanly within timeout; forced termination",
                    })
        finally:
            if daemon_proc is not None and daemon_proc.poll() is None:
                daemon_proc.terminate()
                try:
                    daemon_proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    daemon_proc.kill()
                    daemon_proc.wait(timeout=5.0)
            shutil.rmtree(sock_dir, ignore_errors=True)

        daemon_export = {
            "launched_pid": daemon_proc.pid if daemon_proc is not None else None,
            "reported_pid": reported_pid,
            "pid_verified": pid_verified,
            "clean_shutdown": clean_shutdown,
        }
        if daemon_prof is not None:
            exists = daemon_prof.is_file()
            size = daemon_prof.stat().st_size if exists else 0
            exported = exists and size > 0
            daemon_export["profile_path"] = str(daemon_prof)
            daemon_export["bytes"] = size
            daemon_export["sha256"] = sha256_file(daemon_prof) if exported else ""
            daemon_export["durable_export_ok"] = exported and clean_shutdown
            if not exported:
                commands.append({
                    "cmd": ["daemon", "export-check"],
                    "returncode": 1,
                    "elapsed_ms": 0.0,
                    "stderr_tail": f"daemon trainer did not flush non-empty KOVA_PGO_OUT: {daemon_prof}",
                })

    elif lane_id == "direct":
        files = sorted(lane_dir.glob("*.kova"))
        for idx, src in enumerate(files):
            out_bin = raw_dir / (f"direct_{idx}.exe" if sys.platform == "win32" else f"direct_{idx}")
            env, prof = next_inv_env()
            commands.append(_run_cmd(
                [str(active), "build", "--backend=direct", str(src), "-o", str(out_bin)],
                env=env, expected_profile=prof,
            ))
            if out_bin.is_file():
                run_env, _ = next_inv_env(instrumented=False)
                commands.append(_run_cmd([str(out_bin)], env=run_env))
            env, prof = next_inv_env()
            commands.append(_run_cmd([str(active), "check", "--syntax-only", str(src)], env=env, expected_profile=prof))

    elif lane_id == "generics_verify":
        for src in sorted(lane_dir.glob("*.kova")):
            env, prof = next_inv_env()
            commands.append(_run_cmd([str(active), "check", str(src)], env=env, expected_profile=prof))
            if "verify" in src.name:
                smt_dir = raw_dir / "smt2"
                env, prof = next_inv_env()
                commands.append(_run_cmd(
                    [str(active), "verify", "--emit-only", "--emit-smt2", str(smt_dir), "--json", str(src)],
                    env=env, expected_profile=prof,
                ))
    else:
        raise ValueError(f"unknown training lane: {lane_id}")

    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    rss_after = _peak_rss_kb()
    raw_profiles: list[dict[str, Any]] = []
    for cmd_rec in commands:
        rp = cmd_rec.get("raw_profile")
        if isinstance(rp, Mapping) and rp.get("bytes", 0) > 0:
            raw_profiles.append(dict(rp))
    if daemon_export.get("bytes", 0) > 0:
        raw_profiles.append({
            "path": daemon_export["profile_path"],
            "bytes": daemon_export["bytes"],
            "sha256": daemon_export["sha256"],
        })

    all_ok = bool(commands) and all(c["returncode"] == 0 for c in commands)
    first_prof = raw_profiles[0] if raw_profiles else {"path": "", "sha256": ""}
    receipt: dict[str, Any] = {
        "schema": 1,
        "id": lane_id,
        "weight": weight,
        "description": description,
        "status": "ok" if all_ok else "failed",
        "instrumented": trainer is not None,
        "command_count": len(commands),
        "failed_count": sum(1 for c in commands if c["returncode"] != 0),
        "elapsed_ms": round(elapsed_ms, 3),
        "peak_rss_kb": max(rss_before, rss_after),
        "raw_profile_path": first_prof["path"],
        "raw_profile_sha256": first_prof["sha256"],
        "raw_profiles": raw_profiles,
        "entry_mass": 0,
        "commands": commands,
    }
    if daemon_export:
        receipt["daemon_export"] = daemon_export

    receipt_path = work_root / "receipts" / f"{lane_id}.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


KPGO_V2_HEADER = 160
KPGO_V2_FLAG_INCOMPLETE = 16
KPGO_V2_FLAG_OVERFLOW = 32


def parse_kpgo_v2_stats(path: Path) -> dict[str, int]:
    """Parse exact entry mass & loss counters directly from a KPGO v2 binary file.

    Matches compiler/pgo/kpgo_codec_v2.kova header/record layout without relying
    on truncated JSON `top` summaries.
    """
    data = path.read_bytes()
    if len(data) < KPGO_V2_HEADER or data[0:4] != b"KPGO":
        raise ValueError(f"invalid KPGO v2 magic/header: {path}")
    version, hdr_size, flags, fmt2, endian, ptr_bytes = struct.unpack_from("<HHIBBB", data, 4)
    total_size = struct.unpack_from("<Q", data, 16)[0]
    if version != 2 or hdr_size != KPGO_V2_HEADER or fmt2 != 2 or endian != 1 or ptr_bytes not in (4, 8):
        raise ValueError(f"unsupported KPGO v2 header fields in {path}")
    if total_size != len(data):
        raise ValueError(f"KPGO v2 size mismatch in {path}: header={total_size} actual={len(data)}")
    nf, ns, nr, nslow, triple_len, abi_len = struct.unpack_from("<IIIIHH", data, 24)
    dropped = struct.unpack_from("<Q", data, 144)[0]
    pos = KPGO_V2_HEADER + triple_len + abi_len
    # Skip runs (fixed 112 bytes each).
    pos += nr * 112
    # Skip variable-length function records: 108 + pkg_len(u16@104) + sym_len(u16@106).
    for _ in range(nf):
        if len(data) - pos < 108:
            raise ValueError(f"truncated KPGO v2 function record in {path}")
        pkg_len, sym_len = struct.unpack_from("<HH", data, pos + 104)
        pos += 108 + pkg_len + sym_len
    total_entry_mass = 0
    lost_entry_mass = 0
    for _ in range(ns):
        if len(data) - pos < 48:
            raise ValueError(f"truncated KPGO v2 site record in {path}")
        _fn_idx, _ord_idx, kind, source, _qual, payload_len = struct.unpack_from("<IIBBHI", data, pos)
        _obs, lost = struct.unpack_from("<QQ", data, pos + 32)
        payload_start = pos + 48
        if len(data) - payload_start < payload_len:
            raise ValueError(f"truncated KPGO v2 site payload in {path}")
        if kind == 1 and source == 1 and payload_len == 8:
            total_entry_mass += struct.unpack_from("<Q", data, payload_start)[0]
            lost_entry_mass += lost
        pos = payload_start + payload_len
    expected_tail = nslow * 112
    if len(data) - pos != expected_tail:
        raise ValueError(f"unexpected KPGO v2 trailing bytes in {path}: remaining={len(data) - pos} expected={expected_tail}")
    return {
        "flags": int(flags),
        "dropped": int(dropped),
        "runs": int(nr),
        "functions": int(nf),
        "sites": int(ns),
        "total_entry_mass": int(total_entry_mass),
        "lost_entry_mass": int(lost_entry_mass),
        "profile_partial": 1 if (flags & (KPGO_V2_FLAG_INCOMPLETE | KPGO_V2_FLAG_OVERFLOW)) else 0,
    }


def _inspect_profile_entry_mass(kova: Path, profile_path: Path) -> int:
    """Extract exact total instrumented entry mass from a `.kpgo` v2 file.

    Prefers direct binary parsing (exact, untruncated). Falls back to
    `kova pgo inspect --format=json` ONLY when an explicit aggregate field
    (`total_entry_mass`) is present or when `top[]` is provably untruncated
    (`len(top) >= functions`). Truncated `top[]` lists are rejected fail-closed.
    """
    try:
        stats = parse_kpgo_v2_stats(profile_path)
        if stats["total_entry_mass"] > 0:
            return stats["total_entry_mass"]
    except (OSError, ValueError, struct.error):
        pass
    try:
        proc = subprocess.run(
            [str(kova), "pgo", "inspect", str(profile_path), "--format=json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return 0
        payload = json.loads(proc.stdout)
        explicit = payload.get("total_entry_mass")
        if _is_strict_int(explicit) and explicit > 0:
            return int(explicit)
        top = payload.get("top")
        total_fns = payload.get("functions")
        if isinstance(top, list) and _is_strict_int(total_fns) and len(top) >= total_fns:
            total = sum(
                row["entries"]
                for row in top
                if isinstance(row, Mapping) and row.get("source") == 1 and _is_strict_int(row.get("entries")) and row["entries"] > 0
            )
            if total > 0:
                return int(total)
    except (OSError, json.JSONDecodeError):
        pass
    return 0


def apply_match_report_to_provenance(
    *,
    merged_dir: Path,
    match_report_path: Path,
    out_dir: Path,
    min_hot_mass_pct: int = 90,
    target_triple: str | None = None,
    llvm_major: str | None = None,
) -> dict[str, Any]:
    """Populate real match counters & exact `.kpgo` binary stats into kpgo_provenance.json.

    Requires exact integer `matched_edges` and either exact integer
    `hot_mass_matched`/`hot_mass_total` or fails closed (never estimates
    counts from rounded percentages).
    """
    profile_path = merged_dir / "compiler.kpgo"
    if not profile_path.is_file():
        raise FileNotFoundError(f"canonical merged profile missing: {profile_path}")
    match_data = json.loads(match_report_path.read_text(encoding="utf-8"))
    if match_data.get("schema") != "kova.kpgo-match.v2":
        raise ValueError(f"unexpected match report schema: {match_data.get('schema')!r}")
    overall = match_data.get("overall")
    if not isinstance(overall, Mapping):
        raise ValueError("match report missing 'overall' object")

    stats = parse_kpgo_v2_stats(profile_path)
    total_mass = stats["total_entry_mass"]
    lost_mass = stats["lost_entry_mass"]
    partial = bool(stats["profile_partial"])
    matched_fns = overall.get("matched_fns")
    matched_entries = overall.get("matched_entries")
    matched_edges = overall.get("matched_edges")
    exact_matched_mass = overall.get("hot_mass_matched")
    exact_total_mass = overall.get("hot_mass_total")

    if not _is_strict_int(matched_fns) or not _is_strict_int(matched_entries):
        raise ValueError("match report missing exact integer matched_fns/matched_entries")
    if not _is_strict_int(matched_edges):
        raise ValueError(
            "match report missing exact integer overall.matched_edges (refusing to estimate from percentage)"
        )
    if _is_strict_int(exact_matched_mass) and _is_strict_int(exact_total_mass):
        if exact_total_mass != total_mass:
            raise ValueError(
                f"match report hot_mass_total ({exact_total_mass}) != binary entry mass ({total_mass})"
            )
        hot_mass_matched = exact_matched_mass
    else:
        raise ValueError(
            "match report missing exact integer overall.hot_mass_matched/hot_mass_total "
            "(refusing to derive integer counters from rounded percentage)"
        )
    if total_mass <= 0 or hot_mass_matched < 0 or hot_mass_matched > total_mass:
        raise ValueError(f"invalid hot mass counters: matched={hot_mass_matched} total={total_mass}")

    prov_path = merged_dir / "kpgo_provenance.json"
    prov: dict[str, Any] = json.loads(prov_path.read_text(encoding="utf-8")) if prov_path.is_file() else {
        "schema": 2,
        "compiler_git_sha": detect_git_sha(),
        "source_sha": detect_git_sha(),
        "target_triple": detect_target_triple(target_triple),
        "target": detect_target_triple(target_triple),
        "llvm_major": detect_llvm_major(override=llvm_major),
        "training_lane_manifest": [],
    }
    prov["profile_path"] = str(profile_path.resolve())
    prov["profile_sha256"] = sha256_file(profile_path)
    prov["match_report_path"] = str(match_report_path.resolve())
    prov["match_report_sha256"] = sha256_file(match_report_path)
    prov["hot_mass_total"] = total_mass
    prov["hot_mass_matched"] = hot_mass_matched
    prov["matched_functions"] = matched_fns
    prov["matched_entries"] = matched_entries
    prov["matched_edges"] = matched_edges
    prov["lost_entry_mass"] = lost_mass
    prov["profile_partial"] = partial
    prov["complete"] = (
        not partial
        and lost_mass == 0
        and matched_fns > 0
        and matched_edges > 0
        and 0 < hot_mass_matched <= total_mass
        and 100 * hot_mass_matched >= min_hot_mass_pct * total_mass
    )
    prov_path.write_text(json.dumps(prov, indent=2) + "\n", encoding="utf-8")
    return prov


def _merge_profiles(
    *,
    kova: Path,
    receipts: Sequence[Mapping[str, Any]],
    merged_dir: Path,
    llvm_profdata: Path | None,
    require_all_lanes: bool = False,
) -> dict[str, Any]:
    """Merge per-lane raw profiles using compute_lane_weights() mass normalization."""
    merged_dir.mkdir(parents=True, exist_ok=True)
    by_id: dict[str, Mapping[str, Any]] = {str(r["id"]): r for r in receipts}
    failed = sorted(lid for lid, r in by_id.items() if r.get("status") != "ok")
    missing = sorted(set(REQUIRED_LANE_IDS) - set(by_id.keys())) if require_all_lanes else []

    if failed or missing:
        return {
            "profile_mode": "collection_failed",
            "profile_path": "",
            "profile_sha256": "",
            "merged_inputs": [],
            "weight_plan": None,
            "error": f"incomplete training receipts: failed={failed} missing={missing}",
            "complete": False,
        }

    # Collect per-lane raw profiles and collapse multiple invocations per lane if needed.
    lane_raw_files: dict[str, list[Path]] = {}
    for lid, rec in by_id.items():
        paths: list[Path] = []
        raw_list = rec.get("raw_profiles")
        if isinstance(raw_list, list) and raw_list:
            for item in raw_list:
                p = Path(item.get("path", "")) if isinstance(item, Mapping) else Path()
                if p.is_file() and p.stat().st_size > 0:
                    paths.append(p)
        elif rec.get("raw_profile_path"):
            p = Path(str(rec["raw_profile_path"]))
            if p.is_file() and p.stat().st_size > 0:
                paths.append(p)
        if paths:
            lane_raw_files[lid] = paths

    if lane_raw_files:
        # First collapse multi-invocation lanes into one lane profile.
        lane_merged: dict[str, Path] = {}
        for lid, paths in sorted(lane_raw_files.items()):
            if len(paths) == 1:
                lane_merged[lid] = paths[0]
            else:
                lane_out = merged_dir / f"lane_{lid}.kpgo"
                cmd = [str(kova), "pgo", "merge"]
                for p in paths:
                    cmd.extend(["--input", str(p), "--weight", "1"])
                cmd.extend(["--out", str(lane_out)])
                res = _run_cmd(cmd, env=os.environ)
                if res["returncode"] != 0 or not lane_out.is_file():
                    return {
                        "profile_mode": "kpgo_merge_failed",
                        "profile_path": str(merged_dir / "compiler.kpgo"),
                        "profile_sha256": "",
                        "merged_inputs": [str(p) for p in paths],
                        "weight_plan": None,
                        "error": f"failed to merge invocations for lane {lid}: {res.get('stderr_tail', '')}",
                        "complete": False,
                    }
                lane_merged[lid] = lane_out

        # Compute measured entry mass per lane and normalize via compute_lane_weights().
        target_weights = {lid: TARGET_LANE_WEIGHTS[lid] for lid in lane_merged}
        entry_masses: dict[str, int] = {}
        for lid, path in lane_merged.items():
            rec_mass = by_id[lid].get("entry_mass", 0)
            mass = rec_mass if (_is_strict_int(rec_mass) and rec_mass > 0) else _inspect_profile_entry_mass(kova, path)
            if mass <= 0:
                return {
                    "profile_mode": "kpgo_merge_failed",
                    "profile_path": str(merged_dir / "compiler.kpgo"),
                    "profile_sha256": "",
                    "merged_inputs": [str(p) for p in lane_merged.values()],
                    "weight_plan": None,
                    "error": f"unable to measure positive entry mass for lane {lid}: {path}",
                    "complete": False,
                }
            entry_masses[lid] = mass

        try:
            plan = compute_lane_weights(target_weights, entry_masses)
        except ValueError as err:
            return {
                "profile_mode": "kpgo_merge_failed",
                "profile_path": str(merged_dir / "compiler.kpgo"),
                "profile_sha256": "",
                "merged_inputs": [str(p) for p in lane_merged.values()],
                "weight_plan": None,
                "error": str(err),
                "complete": False,
            }
        if not plan.within_tolerance:
            return {
                "profile_mode": "kpgo_merge_failed",
                "profile_path": str(merged_dir / "compiler.kpgo"),
                "profile_sha256": "",
                "merged_inputs": [str(p) for p in lane_merged.values()],
                "weight_plan": {
                    "weights": plan.weights,
                    "effective_pct": plan.effective_pct,
                    "max_error_pp": plan.max_error_pp,
                    "within_tolerance": False,
                },
                "error": f"normalized lane mass error {plan.max_error_pp:.4f}pp exceeds {WEIGHT_TOLERANCE_PP:.2f}pp",
                "complete": False,
            }

        out_kpgo = merged_dir / "compiler.kpgo"
        cmd = [str(kova), "pgo", "merge"]
        for lid, path in sorted(lane_merged.items()):
            cmd.extend(["--input", str(path), "--weight", str(plan.weights[lid])])
        cmd.extend(["--out", str(out_kpgo)])
        res = _run_cmd(cmd, env=os.environ)
        if res["returncode"] == 0 and out_kpgo.is_file() and out_kpgo.stat().st_size > 0:
            return {
                "profile_mode": "kpgo",
                "profile_path": str(out_kpgo),
                "profile_sha256": sha256_file(out_kpgo),
                "merged_inputs": [str(p) for p in lane_merged.values()],
                "weight_plan": {
                    "weights": plan.weights,
                    "effective_pct": plan.effective_pct,
                    "max_error_pp": plan.max_error_pp,
                    "within_tolerance": True,
                    "multiplier": plan.multiplier,
                },
                "complete": True,
            }
        return {
            "profile_mode": "kpgo_merge_failed",
            "profile_path": str(out_kpgo),
            "profile_sha256": "",
            "merged_inputs": [str(p) for p in lane_merged.values()],
            "weight_plan": None,
            "error": res.get("stderr_tail", "kova pgo merge failed"),
            "complete": False,
        }

    profraws = sorted(merged_dir.parent.rglob("*.profraw"))
    if llvm_profdata is not None and profraws:
        out_profdata = merged_dir / "compiler.profdata"
        res = _run_cmd([str(llvm_profdata), "merge", "-o", str(out_profdata), *map(str, profraws)], env=os.environ)
        if res["returncode"] == 0 and out_profdata.is_file() and out_profdata.stat().st_size > 0:
            return {
                "profile_mode": "llvm-profdata",
                "profile_path": str(out_profdata),
                "profile_sha256": sha256_file(out_profdata),
                "merged_inputs": [str(p) for p in profraws],
                "weight_plan": None,
                "complete": True,
            }
        return {
            "profile_mode": "llvm_profdata_merge_failed",
            "profile_path": str(out_profdata),
            "profile_sha256": "",
            "merged_inputs": [str(p) for p in profraws],
            "weight_plan": None,
            "error": res.get("stderr_tail", "llvm-profdata merge failed"),
            "complete": False,
        }

    return {
        "profile_mode": "none",
        "profile_path": "",
        "profile_sha256": "",
        "merged_inputs": [],
        "weight_plan": None,
        "complete": False,
    }


def _load_receipts(work_root: Path, lane_ids: Sequence[str]) -> tuple[list[dict[str, Any]], list[str]]:
    receipts: list[dict[str, Any]] = []
    missing: list[str] = []
    for lid in lane_ids:
        path = work_root / "receipts" / f"{lid}.json"
        if not path.is_file():
            missing.append(lid)
            continue
        receipts.append(json.loads(path.read_text(encoding="utf-8")))
    return receipts, missing


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path, help="Path to Kova compiler binary")
    parser.add_argument("--trainer", type=Path, help="Optional KPGO-instrumented trainer binary")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for fixtures and receipts")
    parser.add_argument("--merged-dir", type=Path, help="Canonical merged profile/provenance dir (default: <out-dir>/merged)")
    parser.add_argument("--smoke", action="store_true", help="Fast smoke run exercising all 6 lanes")
    parser.add_argument("--split", choices=("train", "holdout", "both"), default="both")
    parser.add_argument("--generate-only", action="store_true", help="Generate manifests & fixtures without executing compiler")
    parser.add_argument("--no-merge", action="store_true", help="Run selected lanes and emit receipts without merging")
    parser.add_argument("--merge-only", action="store_true", help="Merge existing per-lane receipts from --out-dir/receipts")
    parser.add_argument("--apply-match-report", type=Path, help="Update provenance in --merged-dir from kova.kpgo-match.v2 JSON")
    parser.add_argument("--min-hot-mass", type=int, default=90, help="Required hot-mass match percentage (default: 90)")
    parser.add_argument("--llvm-profdata", type=Path, help="Optional llvm-profdata executable for .profraw merging")
    parser.add_argument("--target-triple", help="Explicit target triple override (e.g. from CMake)")
    parser.add_argument("--llvm-major", help="Explicit LLVM major version override (e.g. from CMake)")
    parser.add_argument("--train-seed", type=int, default=DEFAULT_TRAIN_SEED)
    parser.add_argument("--holdout-seed", type=int, default=DEFAULT_HOLDOUT_SEED)
    parser.add_argument("--lanes", help="Comma-separated subset of training lanes")
    parser.add_argument("--json", action="store_true", help="Emit summary JSON on stdout")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    merged_dir = (args.merged_dir or (out_dir / "merged")).resolve()
    merged_dir.mkdir(parents=True, exist_ok=True)

    if args.apply_match_report is not None:
        try:
            prov = apply_match_report_to_provenance(
                merged_dir=merged_dir,
                match_report_path=args.apply_match_report.resolve(),
                out_dir=out_dir,
                min_hot_mass_pct=args.min_hot_mass,
                target_triple=args.target_triple,
                llvm_major=args.llvm_major,
            )
        except (OSError, ValueError, json.JSONDecodeError, struct.error) as err:
            print(f"error: failed to apply match report: {err}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(prov, indent=2))
        else:
            print(
                f"kpgo_training_corpus: match_applied complete={prov['complete']} "
                f"hot_mass={prov['hot_mass_matched']}/{prov['hot_mass_total']} "
                f"fns={prov['matched_functions']} edges={prov['matched_edges']}"
            )
        return 0 if prov["complete"] else 1

    train_manifest_path = out_dir / "train_manifest.json"
    if args.merge_only:
        # Never regenerate training manifest in --merge-only: load actual on-disk manifest.
        if not train_manifest_path.is_file():
            print(f"error: missing training manifest for --merge-only: {train_manifest_path}", file=sys.stderr)
            return 1
        train_manifest = json.loads(train_manifest_path.read_text(encoding="utf-8"))
        _, holdout_manifest, _, holdout_fx = generate_manifests(
            args.train_seed, args.holdout_seed, smoke=args.smoke
        )
        if args.split in ("holdout", "both"):
            _write_fixtures(out_dir, holdout_fx)
            (out_dir / "holdout_manifest.json").write_text(json.dumps(holdout_manifest, indent=2) + "\n", encoding="utf-8")
        try:
            collect_manifest_disk_digests(train_manifest, out_dir)
        except ValueError as err:
            print(f"error: training manifest verification failed: {err}", file=sys.stderr)
            return 1
        train_fx = {}
    else:
        train_manifest, holdout_manifest, train_fx, holdout_fx = generate_manifests(
            args.train_seed, args.holdout_seed, smoke=args.smoke
        )
        if args.split in ("train", "both"):
            _write_fixtures(out_dir, train_fx)
            train_manifest_path.write_text(json.dumps(train_manifest, indent=2) + "\n", encoding="utf-8")
        if args.split in ("holdout", "both"):
            _write_fixtures(out_dir, holdout_fx)
            (out_dir / "holdout_manifest.json").write_text(json.dumps(holdout_manifest, indent=2) + "\n", encoding="utf-8")
        if args.split == "both":
            verify_disjointness(train_manifest, holdout_manifest, train_root=out_dir, holdout_root=out_dir)

    selected_lanes = list(REQUIRED_LANE_IDS)
    if args.lanes:
        requested = [item.strip() for item in args.lanes.split(",") if item.strip()]
        unknown = [item for item in requested if item not in set(REQUIRED_LANE_IDS)]
        if unknown:
            print(f"error: unknown lanes: {unknown}", file=sys.stderr)
            return 2
        selected_lanes = requested

    receipts: list[dict[str, Any]] = []
    missing_receipts: list[str] = []
    merge_info: dict[str, Any] = {
        "profile_mode": "none",
        "profile_path": "",
        "profile_sha256": "",
        "merged_inputs": [],
        "weight_plan": None,
        "complete": False,
    }
    instrumented_expected = args.trainer is not None

    if args.merge_only:
        if args.kova is None:
            print("error: --kova is required with --merge-only", file=sys.stderr)
            return 2
        kova = args.kova.resolve()
        receipts, missing_receipts = _load_receipts(out_dir, REQUIRED_LANE_IDS)
        merge_info = _merge_profiles(
            kova=kova,
            receipts=receipts,
            merged_dir=merged_dir,
            llvm_profdata=args.llvm_profdata,
            require_all_lanes=True,
        )
    elif not args.generate_only:
        if args.kova is None:
            print("error: --kova is required unless --generate-only is set", file=sys.stderr)
            return 2
        kova = args.kova.resolve()
        if not kova.is_file():
            print(f"error: kova binary not found: {kova}", file=sys.stderr)
            return 2
        trainer = args.trainer.resolve() if args.trainer else None
        if trainer is not None and not trainer.is_file():
            print(f"error: trainer binary not found: {trainer}", file=sys.stderr)
            return 2

        cache_root = out_dir / "cache"
        for lane_id, weight, desc in TRAINING_LANES:
            if lane_id not in selected_lanes:
                continue
            receipt = _run_lane(
                lane_id, weight, desc,
                kova=kova,
                trainer=trainer,
                work_root=out_dir,
                cache_root=cache_root,
                smoke=args.smoke,
            )
            receipts.append(receipt)
        if not args.no_merge:
            merge_info = _merge_profiles(
                kova=kova,
                receipts=receipts,
                merged_dir=merged_dir,
                llvm_profdata=args.llvm_profdata,
                require_all_lanes=instrumented_expected,
            )

    lane_manifest = [
        {
            "id": r["id"],
            "weight": r["weight"],
            "status": r["status"],
            "elapsed_ms": r["elapsed_ms"],
            "raw_profile_path": r["raw_profile_path"],
            "raw_profile_sha256": r["raw_profile_sha256"],
        }
        for r in receipts
    ] if receipts else [
        {"id": lane_id, "weight": weight, "status": "generated"}
        for lane_id, weight, _ in TRAINING_LANES
        if lane_id in selected_lanes
    ]
    (out_dir / "lane_manifest.json").write_text(json.dumps(lane_manifest, indent=2) + "\n", encoding="utf-8")

    git_sha = detect_git_sha()
    triple = detect_target_triple(args.target_triple)
    llvm_major = detect_llvm_major(args.llvm_profdata, args.llvm_major)
    training_files = [
        {"realpath": os.path.realpath(str(out_dir / f["relpath"])), "sha256": f["sha256"]}
        for w in train_manifest.get("workloads", ())
        for f in w.get("files", ())
        if (out_dir / f["relpath"]).is_file()
    ]
    provenance = {
        "schema": 2,
        "compiler_git_sha": git_sha,
        "source_sha": git_sha,
        "target_triple": triple,
        "target": triple,
        "llvm_major": llvm_major,
        "corpus_digest": train_manifest["corpus_digest"],
        "holdout_digest": holdout_manifest["corpus_digest"],
        "training_manifest_path": str(train_manifest_path.resolve()),
        "training_files": training_files,
        "training_content_digests": train_manifest["content_digests"],
        "disjoint_verified": args.split == "both",
        "profile_mode": merge_info["profile_mode"],
        "profile_path": merge_info["profile_path"],
        "profile_sha256": merge_info["profile_sha256"],
        "weight_plan": merge_info.get("weight_plan"),
        "complete": bool(merge_info["complete"]),
        "profile_partial": not bool(merge_info["complete"]),
        "smoke": bool(args.smoke),
        "training_lane_manifest": lane_manifest,
    }
    if not args.no_merge:
        (merged_dir / "kpgo_provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")

    failed_lanes = [r["id"] for r in receipts if r["status"] != "ok"]
    merge_failed = merge_info["profile_mode"].endswith("_failed") or (
        (args.merge_only or (instrumented_expected and not args.no_merge))
        and not merge_info["complete"]
    )
    ok = not failed_lanes and not missing_receipts and not merge_failed
    summary = {
        "status": "ok" if ok else "failed",
        "smoke": bool(args.smoke),
        "generate_only": bool(args.generate_only),
        "merge_only": bool(args.merge_only),
        "lanes_run": [r["id"] for r in receipts],
        "failed_lanes": failed_lanes,
        "missing_receipts": missing_receipts,
        "train_corpus_digest": train_manifest["corpus_digest"],
        "holdout_corpus_digest": holdout_manifest["corpus_digest"],
        "disjoint_verified": args.split == "both",
        "profile_mode": merge_info["profile_mode"],
        "profile_path": merge_info["profile_path"],
        "merge_error": merge_info.get("error", ""),
        "provenance_path": str(merged_dir / "kpgo_provenance.json"),
    }
    (out_dir / "corpus_report.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"kpgo_training_corpus: status={summary['status']} "
            f"lanes={len(receipts)} failed={failed_lanes} missing={missing_receipts} "
            f"disjoint={summary['disjoint_verified']} profile_mode={merge_info['profile_mode']}"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
