#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/export_kova_isa.py --verify
"""Deterministically export `packages/kova_isa/` to a standalone `kova-pkg/isa`
package directory and optionally verify zero monorepo dependencies + full tests.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
EXPORT_ITEMS = (
    "mod.kova",
    "README.md",
    "LICENSE",
    "LICENSE-APACHE",
    "LICENSE-MIT",
    "x",
    "tests",
)
TEST_FILES = (
    "tests/core_test.kova",
    "tests/aarch64_test.kova",
    "tests/x86_64_test.kova",
    "tests/exec_mem_test.kova",
    "tests/linker_test.kova",
)


def find_kova(repo_root: Path, override: str | None) -> str:
    if override:
        return override
    for candidate in (
        os.environ.get("KOVA"),
        "/tmp/bld-053-u3/stage1-bin/kova",
        "/tmp/kova-052-boot/kova",
        str(repo_root / "build/kova"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return shutil.which("kova") or "/tmp/kova-052-boot/kova"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def validate_export_destination(repo_root: Path, src_root: Path, out_dir: Path) -> str | None:
    """Refuse destructive export destinations overlapping source, repo root, or filesystem root."""
    repo_res = repo_root.resolve(strict=False)
    src_res = src_root.resolve(strict=False)
    out_res = out_dir.resolve(strict=False)
    if out_res == out_res.parent:
        return f"refusing to export to filesystem root: {out_res}"
    if out_res == src_res or out_res in src_res.parents or src_res in out_res.parents:
        return f"refusing to export to path overlapping canonical source {src_res}: {out_res}"
    if out_res == repo_res or out_res in repo_res.parents or repo_res in out_res.parents:
        return f"refusing to export to path overlapping repository root {repo_res}: {out_res}"
    return None


def export_tree(repo_root: Path, out_dir: Path) -> dict[str, str]:
    src_root = (repo_root / "packages/kova_isa").resolve(strict=False)
    if not src_root.is_dir():
        raise FileNotFoundError(f"missing canonical source tree: {src_root}")
    out_res = out_dir.resolve(strict=False)
    err = validate_export_destination(repo_root, src_root, out_res)
    if err is not None:
        raise ValueError(err)

    # Stage into a fresh temp directory first, verify hygiene, then swap cleanly.
    out_res.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".kova-isa-stage-", dir=str(out_res.parent)) as stage_tmp:
        stage_dir = Path(stage_tmp) / "export"
        stage_dir.mkdir(parents=True, exist_ok=True)
        for item in EXPORT_ITEMS:
            src = src_root / item
            dst = stage_dir / item
            if not src.exists():
                raise FileNotFoundError(f"missing export item: {src}")
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.o", "*.dSYM"))
            else:
                shutil.copy2(src, dst)
        issues = check_standalone_hygiene(stage_dir)
        if issues:
            raise ValueError("; ".join(issues))
        if out_res.exists():
            backup = Path(stage_tmp) / "prev"
            out_res.rename(backup)
            try:
                stage_dir.rename(out_res)
            except BaseException:
                backup.rename(out_res)
                raise
        else:
            stage_dir.rename(out_res)

    # Deterministic sorted manifest digest.
    manifest: dict[str, str] = {}
    for p in sorted(out_res.rglob("*")):
        if p.is_file():
            rel = p.relative_to(out_res).as_posix()
            manifest[rel] = sha256_file(p)
    return manifest


def check_standalone_hygiene(export_dir: Path) -> list[str]:
    issues: list[str] = []
    forbidden = ("import stage1", "import compiler", "../../compiler", "packages/kova_isa")
    for p in sorted(export_dir.rglob("*.kova")):
        text = p.read_text(encoding="utf-8")
        if "\r\n" in text:
            issues.append(f"CRLF line endings in {p.relative_to(export_dir).as_posix()}")
        for tok in forbidden:
            if tok in text:
                issues.append(f"forbidden monorepo reference {tok!r} in {p.relative_to(export_dir).as_posix()}")
    return issues


def run_standalone_tests(export_dir: Path, repo_root: Path, kova_bin: str, backend_rsp: str | None) -> int:
    env = os.environ.copy()
    env.setdefault("KOVA_SOURCE_ROOT", str(repo_root))
    if backend_rsp:
        env["KOVA_BACKEND_RSP"] = backend_rsp
    elif "KOVA_BACKEND_RSP" not in env and Path("/tmp/bld-053-int/keel_backend_libs.rsp").is_file():
        env["KOVA_BACKEND_RSP"] = "/tmp/bld-053-int/keel_backend_libs.rsp"
    for rel in TEST_FILES:
        test_path = export_dir / rel
        if not test_path.is_file():
            print(f"[FAIL] missing test file in export: {rel}", file=sys.stderr)
            return 1
        print(f"=== standalone kova test {rel} ({kova_bin}) ===")
        proc = subprocess.run([kova_bin, "test", rel], cwd=str(export_dir), env=env)
        if proc.returncode != 0:
            print(f"[FAIL] {rel} exited {proc.returncode}", file=sys.stderr)
            return proc.returncode
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=None, help="destination directory for exported package")
    parser.add_argument("--verify", action="store_true", help="verify determinism, hygiene, and standalone tests")
    parser.add_argument("--kova", type=str, default=None, help="override kova compiler binary for verification")
    parser.add_argument("--backend-rsp", type=str, default=None, help="override KOVA_BACKEND_RSP")
    args = parser.parse_args(argv)
    repo_root = args.root.resolve()

    if args.out is not None:
        try:
            manifest = export_tree(repo_root, args.out)
        except (ValueError, FileNotFoundError) as exc:
            print(f"[FAIL] {exc}", file=sys.stderr)
            return 2
        out_res = args.out.resolve(strict=False)
        print(f"Exported {len(manifest)} files to {out_res}")
        if args.verify:
            kova_bin = find_kova(repo_root, args.kova)
            return run_standalone_tests(out_res, repo_root, kova_bin, args.backend_rsp)
        return 0

    with tempfile.TemporaryDirectory(prefix="kova-isa-export-") as tmp1, tempfile.TemporaryDirectory(prefix="kova-isa-export2-") as tmp2:
        d1 = Path(tmp1) / "isa"
        d2 = Path(tmp2) / "isa"
        m1 = export_tree(repo_root, d1)
        m2 = export_tree(repo_root, d2)
        if m1 != m2:
            print("[FAIL] non-deterministic export manifest", file=sys.stderr)
            return 1
        issues = check_standalone_hygiene(d1)
        if issues:
            for issue in issues:
                print(f"[FAIL] {issue}", file=sys.stderr)
            return 1
        tree_hash = hashlib.sha256(
            "".join(f"{k}:{v}\n" for k, v in sorted(m1.items())).encode("utf-8")
        ).hexdigest()
        print(f"Deterministic export PASS: {len(m1)} files, tree_sha256={tree_hash}")
        if args.verify:
            kova_bin = find_kova(repo_root, args.kova)
            rc = run_standalone_tests(d1, repo_root, kova_bin, args.backend_rsp)
            if rc != 0:
                return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
