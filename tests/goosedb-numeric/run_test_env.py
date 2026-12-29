"""Shared deterministic environment helpers for GooseDB numeric tests."""
from __future__ import annotations

import atexit
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def source_std_dir() -> Path:
    configured = os.environ.get("KOVA_STD_DIR")
    if configured and Path(configured).is_dir():
        return Path(configured).resolve()
    return (ROOT / "std").resolve()


def stage_std(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    std = root / "std"
    shutil.copytree(source_std_dir(), std, dirs_exist_ok=True)
    # The staged SDK must provide the matching rt.* modules for std imports.
    shutil.copytree(ROOT / "runtime", root / "runtime", dirs_exist_ok=True)
    civil = std / "time/civil/civil.kova"
    source = civil.read_text(encoding="utf-8").replace(
        'let mut bytes: [RFC3339_MAX_LEN]u8 = [builtin.truncate[u8](0); 35]\n        let mut i = 0\n        while i < length {\n            bytes[i] = builtin.to[u8](text[i])',
        'let mut bytes: [RFC3339_MAX_LEN]u8 = [builtin.truncate[u8](0); 35]\n        let tb = text.as_bytes()\n        let mut i = 0\n        while i < length {\n            bytes[i] = tb[i]',
    )
    with civil.open("w", encoding="utf-8", newline="\n") as f:
        f.write(source)
    return std


def build_sysroot(kova: Path, root: Path, std: Path) -> Path:
    sysroot = root / "std.sysroot"
    proc = subprocess.run(
        [str(kova), "sysroot", "build", "--std-dir", str(std), "-o", str(sysroot)],
        env={**os.environ, "KOVA_INSTALLED_ROOT": str(root), "KOVA_STD_DIR": str(std),
             "KEEL_STD_DIR": str(std)},
        text=True, capture_output=True, encoding="utf-8", errors="replace", timeout=240,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stdout + proc.stderr)
    return sysroot


_STAGED: tuple[tempfile.TemporaryDirectory, dict[str, str]] | None = None


def _cleanup() -> None:
    global _STAGED
    if _STAGED is not None:
        _STAGED[0].cleanup()
        _STAGED = None


atexit.register(_cleanup)


def environment(cache: Path | None = None) -> dict[str, str]:
    global _STAGED
    if _STAGED is not None:
        staged_env = dict(_STAGED[1])
    else:
        staged = tempfile.TemporaryDirectory(prefix="kov2043-std-")
        root = Path(staged.name) / "root"
        root.mkdir(parents=True, exist_ok=True)
        std = stage_std(root)
        kova = Path(os.environ["KOVA_BIN"]).resolve()
        sysroot = build_sysroot(kova, root, std)
        staged_env = {
            "KOVA_INSTALLED_ROOT": str(root),
            "KEEL_INSTALLED_ROOT": str(root),
            "KOVA_STD_DIR": str(std),
            "KEEL_STD_DIR": str(std),
            "KOVA_STD_SYSROOT": str(sysroot),
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "PYTHONUTF8": "1",
        }
        _STAGED = (staged, staged_env)
    if cache is not None:
        staged_env["KEEL_GLOBAL_CACHE_DIR"] = str(cache)
    return staged_env
