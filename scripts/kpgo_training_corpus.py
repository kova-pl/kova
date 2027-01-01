#!/usr/bin/env python3
"""Deterministic 6-lane KPGO training corpus and independent holdout harness.

Implements SDD-06 §6.5 (weighted training corpus) and §6.8 (independent holdout
suite with strict content-digest disjointness), plus provenance metadata
generation and optional profile merging via ``llvm-profdata`` or
``kova pgo merge``.

Standard library only. Safe to invoke on macOS ARM64, Linux x86_64/aarch64,
and Windows x64.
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
        sha = proc.stdout.strip()
        if proc.returncode == 0 and len(sha) == 40:
            return sha
    except OSError:
        pass
    return "unknown"


def detect_target_triple() -> str:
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
        return f"{arch}-unknown-linux-gnu"
    if system == "windows":
        return f"{arch}-pc-windows-msvc"
    return f"{arch}-unknown-{system or 'unknown'}"


def detect_llvm_major(llvm_profdata: Path | None = None) -> str:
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
        pkg = f"pkg{idx:03d}"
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
        _ = pkg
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
    files = [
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
    return files


def generate_training_fixtures(seed: int = DEFAULT_TRAIN_SEED, *, smoke: bool = False) -> dict[str, list[FixtureFile]]:
    """Deterministically build fixture content maps for all 6 training lanes."""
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
    """Deterministically build fixture content maps for all 8 holdout workloads."""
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
    train_manifest = _build_manifest(
        split="train",
        seed=train_seed,
        fixture_map=train_fx,
        meta_rows=TRAINING_LANES,
    )
    holdout_manifest = _build_manifest(
        split="holdout",
        seed=holdout_seed,
        fixture_map=holdout_fx,
        meta_rows=HOLDOUT_WORKLOADS,
    )
    verify_disjointness(train_manifest, holdout_manifest)
    return train_manifest, holdout_manifest, train_fx, holdout_fx


def verify_disjointness(train_manifest: Mapping[str, Any], holdout_manifest: Mapping[str, Any]) -> None:
    """Fail closed if training and holdout share any content digest or file path."""
    train_digests = set(train_manifest.get("content_digests", ()))
    holdout_digests = set(holdout_manifest.get("content_digests", ()))
    overlap_digests = sorted(train_digests & holdout_digests)
    if overlap_digests:
        raise ValueError(f"training and holdout content digests overlap: {overlap_digests[:5]}")
    train_paths = {
        f["relpath"]
        for w in train_manifest.get("workloads", ())
        for f in w.get("files", ())
    }
    holdout_paths = {
        f["relpath"]
        for w in holdout_manifest.get("workloads", ())
        for f in w.get("files", ())
    }
    overlap_paths = sorted(train_paths & holdout_paths)
    if overlap_paths:
        raise ValueError(f"training and holdout relative paths overlap: {overlap_paths[:5]}")


def compute_lane_weights(
    target_weights: Mapping[str, int],
    entry_masses: Mapping[str, int],
    *,
    tolerance_pp: float = WEIGHT_TOLERANCE_PP,
) -> WeightPlan:
    """Compute integer weights in 1..1_000_000 normalizing lane entry masses.

    Implements SDD-06 §6.5: m_i = w_i / M_i, choosing the largest safe common
    multiplier K such that 1 <= round(K * m_i) <= 1_000_000 without uint64
    counter overflow.
    """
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
    # Guard uint64 sum overflow across scaled entry masses.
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
    required_lanes: Sequence[str] | None = None,
    require_profile_hash: bool = True,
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
    elif required_lanes:
        present = {item.get("id") for item in lanes if isinstance(item, Mapping)}
        missing = sorted(set(required_lanes) - present)
        if missing:
            errors.append(f"missing training lanes in provenance: {missing}")

    if prov.get("complete") is not True:
        errors.append("provenance complete flag is not true")
    if prov.get("profile_partial") is True:
        errors.append("profile is marked partial")

    prof_sha = str(prov.get("profile_sha256", "")).strip().lower()
    if require_profile_hash:
        if len(prof_sha) != 64 or any(c not in "0123456789abcdef" for c in prof_sha):
            errors.append("invalid or missing profile_sha256")
        if profile_path is not None:
            if not profile_path.is_file():
                errors.append(f"profile file missing: {profile_path}")
            else:
                actual_sha = sha256_file(profile_path)
                if actual_sha != prof_sha:
                    errors.append(f"profile SHA-256 mismatch: expected {prof_sha}, got {actual_sha}")

    if "hot_mass_total" in prov or "hot_mass_matched" in prov:
        matched = prov.get("hot_mass_matched")
        total = prov.get("hot_mass_total")
        if not isinstance(matched, int) or not isinstance(total, int) or total <= 0 or matched < 0:
            errors.append("invalid hot_mass counters")
        elif 100 * matched < min_hot_mass_pct * total:
            pct = 100.0 * matched / total
            errors.append(f"hot mass match {pct:.2f}% below required {min_hot_mass_pct}%")
        lost = prov.get("lost_entry_mass", 0)
        if not isinstance(lost, int) or lost != 0:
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
    # Darwin reports ru_maxrss in bytes; Linux reports KiB.
    raw = int(obj.ru_maxrss)
    return raw // 1024 if sys.platform == "darwin" else raw


def _run_cmd(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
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
    return {
        "cmd": list(cmd),
        "returncode": proc.returncode,
        "elapsed_ms": round(elapsed_ms, 3),
        "stdout_tail": proc.stdout[-400:] if proc.stdout else "",
        "stderr_tail": proc.stderr[-400:] if proc.stderr else "",
    }


def _short_socket_dir() -> Path:
    # Unix domain socket paths are capped near 104 bytes on macOS.
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return Path(tempfile.mkdtemp(prefix="kpd-", dir=str(base)))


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
    raw_profile = raw_dir / "compiler.kpgo"

    base_env = os.environ.copy()
    base_env["KOVA_DAEMON"] = "0"
    base_env["KOVA_GLOBAL_CACHE_DIR"] = str(lane_cache)
    base_env["KEEL_GLOBAL_CACHE_DIR"] = str(lane_cache)
    if trainer is not None:
        base_env["KOVA_PGO_OUT"] = str(raw_profile)

    commands: list[dict[str, Any]] = []
    t0 = time.perf_counter_ns()
    rss_before = _peak_rss_kb()

    if lane_id == "stage1":
        files = sorted(lane_dir.glob("*.kova"))
        for idx, src in enumerate(files):
            commands.append(_run_cmd(
                [str(active), "check", "--syntax-only", str(src)],
                env=base_env,
            ))
            cbpir_out = raw_dir / f"stage1_{idx}.cbpir"
            obj_out = raw_dir / f"stage1_{idx}.o"
            commands.append(_run_cmd(
                [str(active), "build", str(src), "--emit-obj", "--emit-cbpir", str(cbpir_out), "-o", str(obj_out)],
                env=base_env,
            ))

    elif lane_id == "b10_cold":
        env = dict(base_env)
        env["KOVA_NO_CACHE"] = "1"
        commands.append(_run_cmd(
            [str(active), "check", str(lane_dir / "src" / "main.kova"), "--global-cache-dir", str(lane_cache)],
            env=env,
            cwd=lane_dir,
        ))
        out_bin = raw_dir / ("b10_cold.exe" if sys.platform == "win32" else "b10_cold")
        commands.append(_run_cmd(
            [str(active), "build", str(lane_dir / "src" / "main.kova"), "--global-cache-dir", str(lane_cache), "-o", str(out_bin)],
            env=env,
            cwd=lane_dir,
        ))

    elif lane_id == "b10_edits":
        main_src = lane_dir / "src" / "main.kova"
        # Prime workspace.
        commands.append(_run_cmd(
            [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
            env=base_env,
            cwd=lane_dir,
        ))
        # No-op incremental check.
        commands.append(_run_cmd(
            [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
            env=base_env,
            cwd=lane_dir,
        ))
        # Leaf-body edit.
        leaf_files = sorted((lane_dir / "src").glob("*/*.kova"))
        if leaf_files:
            leaf_path = leaf_files[-1]
            orig = leaf_path.read_text(encoding="utf-8")
            edited = orig.replace("    return 3\n", "    return 5\n", 1)
            leaf_path.write_text(edited, encoding="utf-8")
            try:
                commands.append(_run_cmd(
                    [str(active), "check", str(main_src), "--global-cache-dir", str(lane_cache)],
                    env=base_env,
                    cwd=lane_dir,
                ))
            finally:
                leaf_path.write_text(orig, encoding="utf-8")

    elif lane_id == "daemon":
        sock_dir = _short_socket_dir()
        sock_path = sock_dir / "k.sock"
        daemon_env = dict(base_env)
        daemon_env["KOVA_DAEMON_SOCK"] = str(sock_path)
        daemon_env["KOVA_DAEMON_IDLE_SECS"] = "0"
        daemon_env["KOVA_CGU_JOBS"] = "2"
        daemon_proc: subprocess.Popen[str] | None = None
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
            while time.monotonic() < deadline:
                if daemon_proc.poll() is not None:
                    break
                st = subprocess.run(
                    [str(kova), "daemon", "status", "--socket", str(sock_path), "--json"],
                    env=daemon_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if st.returncode == 0 and sock_path.exists():
                    ready = True
                    commands.append({"cmd": ["daemon", "status"], "returncode": 0, "elapsed_ms": 0.0})
                    break
                time.sleep(0.05)
            if not ready:
                commands.append({
                    "cmd": [str(active), "daemon", "serve", "--socket", str(sock_path)],
                    "returncode": 1,
                    "elapsed_ms": 0.0,
                    "stderr_tail": "daemon did not become ready",
                })
            else:
                client_env = dict(base_env)
                client_env["KOVA_DAEMON"] = "1"
                client_env["KOVA_DAEMON_STRICT"] = "1"
                client_env["KOVA_DAEMON_SOCK"] = str(sock_path)
                files = sorted(lane_dir.glob("*.kova"))
                reps = 2 if smoke else 20
                for idx in range(reps):
                    src = files[idx % len(files)]
                    commands.append(_run_cmd(
                        [str(kova), "check", str(src)],
                        env=client_env,
                    ))
                commands.append(_run_cmd(
                    [str(kova), "daemon", "stop", "--socket", str(sock_path), "--json"],
                    env=daemon_env,
                ))
        finally:
            if daemon_proc is not None:
                try:
                    daemon_proc.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    daemon_proc.terminate()
                    try:
                        daemon_proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        daemon_proc.kill()
                        daemon_proc.wait(timeout=5.0)
            shutil.rmtree(sock_dir, ignore_errors=True)

    elif lane_id == "direct":
        files = sorted(lane_dir.glob("*.kova"))
        for idx, src in enumerate(files):
            out_bin = raw_dir / (f"direct_{idx}.exe" if sys.platform == "win32" else f"direct_{idx}")
            commands.append(_run_cmd(
                [str(active), "build", "--backend=direct", str(src), "-o", str(out_bin)],
                env=base_env,
            ))
            if out_bin.is_file():
                commands.append(_run_cmd([str(out_bin)], env=base_env))
            commands.append(_run_cmd(
                [str(active), "check", "--syntax-only", str(src)],
                env=base_env,
            ))

    elif lane_id == "generics_verify":
        for src in sorted(lane_dir.glob("*.kova")):
            commands.append(_run_cmd([str(active), "check", str(src)], env=base_env))
            if "verify" in src.name:
                smt_dir = raw_dir / "smt2"
                commands.append(_run_cmd(
                    [str(active), "verify", "--emit-only", "--emit-smt2", str(smt_dir), "--json", str(src)],
                    env=base_env,
                ))
    else:
        raise ValueError(f"unknown training lane: {lane_id}")

    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    rss_after = _peak_rss_kb()
    all_ok = bool(commands) and all(c["returncode"] == 0 for c in commands)
    profile_exists = raw_profile.is_file() and raw_profile.stat().st_size > 0
    receipt = {
        "schema": 1,
        "id": lane_id,
        "weight": weight,
        "description": description,
        "status": "ok" if all_ok else "failed",
        "command_count": len(commands),
        "failed_count": sum(1 for c in commands if c["returncode"] != 0),
        "elapsed_ms": round(elapsed_ms, 3),
        "peak_rss_kb": max(rss_before, rss_after),
        "raw_profile_path": str(raw_profile) if profile_exists else "",
        "raw_profile_sha256": sha256_file(raw_profile) if profile_exists else "",
        "commands": commands,
    }
    receipt_path = work_root / "receipts" / f"{lane_id}.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


def _merge_profiles(
    *,
    kova: Path,
    receipts: Sequence[Mapping[str, Any]],
    merged_dir: Path,
    llvm_profdata: Path | None,
) -> dict[str, Any]:
    merged_dir.mkdir(parents=True, exist_ok=True)
    kpgo_inputs = [
        (r["id"], int(r["weight"]), Path(r["raw_profile_path"]))
        for r in receipts
        if r.get("raw_profile_path") and Path(r["raw_profile_path"]).is_file()
    ]
    if kpgo_inputs:
        out_kpgo = merged_dir / "compiler.kpgo"
        cmd = [str(kova), "pgo", "merge"]
        for _lid, weight, path in kpgo_inputs:
            cmd.extend(["--input", str(path), "--weight", str(max(1, min(MAX_KPGO_WEIGHT, weight)))])
        cmd.extend(["--out", str(out_kpgo)])
        res = _run_cmd(cmd, env=os.environ)
        if res["returncode"] == 0 and out_kpgo.is_file():
            return {
                "profile_mode": "kpgo",
                "profile_path": str(out_kpgo),
                "profile_sha256": sha256_file(out_kpgo),
                "merged_inputs": [str(p) for _, _, p in kpgo_inputs],
                "complete": True,
            }
        return {
            "profile_mode": "kpgo_merge_failed",
            "profile_path": str(out_kpgo),
            "profile_sha256": "",
            "error": res.get("stderr_tail", ""),
            "complete": False,
        }

    profraws = sorted(merged_dir.parent.rglob("*.profraw"))
    if llvm_profdata is not None and profraws:
        out_profdata = merged_dir / "compiler.profdata"
        res = _run_cmd([str(llvm_profdata), "merge", "-o", str(out_profdata), *map(str, profraws)], env=os.environ)
        if res["returncode"] == 0 and out_profdata.is_file():
            return {
                "profile_mode": "llvm-profdata",
                "profile_path": str(out_profdata),
                "profile_sha256": sha256_file(out_profdata),
                "merged_inputs": [str(p) for p in profraws],
                "complete": True,
            }
    return {
        "profile_mode": "none",
        "profile_path": "",
        "profile_sha256": "",
        "merged_inputs": [],
        "complete": False,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path, help="Path to Kova compiler binary")
    parser.add_argument("--trainer", type=Path, help="Optional KPGO-instrumented trainer binary")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for fixtures, receipts, and provenance")
    parser.add_argument("--smoke", action="store_true", help="Fast smoke run exercising all 6 lanes")
    parser.add_argument("--split", choices=("train", "holdout", "both"), default="both")
    parser.add_argument("--generate-only", action="store_true", help="Generate manifests & fixtures without executing compiler")
    parser.add_argument("--llvm-profdata", type=Path, help="Optional llvm-profdata executable for .profraw merging")
    parser.add_argument("--train-seed", type=int, default=DEFAULT_TRAIN_SEED)
    parser.add_argument("--holdout-seed", type=int, default=DEFAULT_HOLDOUT_SEED)
    parser.add_argument("--lanes", help="Comma-separated subset of training lanes")
    parser.add_argument("--json", action="store_true", help="Emit summary JSON on stdout")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    train_manifest, holdout_manifest, train_fx, holdout_fx = generate_manifests(
        args.train_seed, args.holdout_seed, smoke=args.smoke
    )
    if args.split in ("train", "both"):
        _write_fixtures(out_dir, train_fx)
        (out_dir / "train_manifest.json").write_text(json.dumps(train_manifest, indent=2) + "\n", encoding="utf-8")
    if args.split in ("holdout", "both"):
        _write_fixtures(out_dir, holdout_fx)
        (out_dir / "holdout_manifest.json").write_text(json.dumps(holdout_manifest, indent=2) + "\n", encoding="utf-8")

    selected_lanes = [name for name, _, _ in TRAINING_LANES]
    if args.lanes:
        requested = [item.strip() for item in args.lanes.split(",") if item.strip()]
        valid = set(selected_lanes)
        unknown = [item for item in requested if item not in valid]
        if unknown:
            print(f"error: unknown lanes: {unknown}", file=sys.stderr)
            return 2
        selected_lanes = requested

    receipts: list[dict[str, Any]] = []
    merge_info: dict[str, Any] = {
        "profile_mode": "none",
        "profile_path": "",
        "profile_sha256": "",
        "merged_inputs": [],
        "complete": False,
    }
    if not args.generate_only:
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
        merge_info = _merge_profiles(
            kova=kova,
            receipts=receipts,
            merged_dir=out_dir / "merged",
            llvm_profdata=args.llvm_profdata,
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
    triple = detect_target_triple()
    llvm_major = detect_llvm_major(args.llvm_profdata)
    provenance = {
        "schema": 2,
        "compiler_git_sha": git_sha,
        "source_sha": git_sha,
        "target_triple": triple,
        "target": triple,
        "llvm_major": llvm_major,
        "corpus_digest": train_manifest["corpus_digest"],
        "holdout_digest": holdout_manifest["corpus_digest"],
        "disjoint_verified": True,
        "profile_mode": merge_info["profile_mode"],
        "profile_path": merge_info["profile_path"],
        "profile_sha256": merge_info["profile_sha256"],
        "complete": bool(merge_info["complete"]),
        "smoke": bool(args.smoke),
        "training_lane_manifest": lane_manifest,
    }
    merged_dir = out_dir / "merged"
    merged_dir.mkdir(parents=True, exist_ok=True)
    (merged_dir / "kpgo_provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")

    failed_lanes = [r["id"] for r in receipts if r["status"] != "ok"]
    summary = {
        "status": "ok" if not failed_lanes else "failed",
        "smoke": bool(args.smoke),
        "generate_only": bool(args.generate_only),
        "lanes_run": [r["id"] for r in receipts],
        "failed_lanes": failed_lanes,
        "train_corpus_digest": train_manifest["corpus_digest"],
        "holdout_corpus_digest": holdout_manifest["corpus_digest"],
        "disjoint_verified": True,
        "profile_mode": merge_info["profile_mode"],
        "provenance_path": str(merged_dir / "kpgo_provenance.json"),
    }
    (out_dir / "corpus_report.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"kpgo_training_corpus: status={summary['status']} "
            f"lanes={len(receipts)} failed={failed_lanes} "
            f"disjoint=True profile_mode={merge_info['profile_mode']}"
        )
    return 0 if not failed_lanes else 1


if __name__ == "__main__":
    sys.exit(main())
