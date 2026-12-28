"""Shared helpers for the Final Wave A CLI suites."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def find_repo_root() -> Path:
    for directory in (Path(__file__).resolve(), *Path(__file__).resolve().parents):
        if (directory / "CMakeLists.txt").is_file():
            return directory
    raise RuntimeError("unable to locate repository root")


def find_kova_bin() -> Path:
    override = os.environ.get("KOVA_BIN")
    if override:
        return Path(override).resolve()
    root = find_repo_root()
    names = ["kova.exe", "kova"] if os.name == "nt" else ["kova"]
    for directory in ("build", "build/bin", "build/stage1"):
        for name in names:
            candidate = root / directory / name
            if candidate.is_file():
                return candidate
    raise RuntimeError("unable to find Kova binary; set KOVA_BIN")


def run_kova(args: list[str], cwd: Path, *, env_overrides: dict[str, str] | None = None,
             unset_z3: bool = False, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    root = find_repo_root()
    env["KOVA_SOURCE_ROOT"] = str(root)
    env["KOVA_STD_DIR"] = str(root / "std")
    env["KEEL_SOURCE_ROOT"] = str(root)
    env["KEEL_STD_DIR"] = str(root / "std")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("KOVA_NO_CACHE", "1")
    if unset_z3:
        env.pop("Z3_BIN", None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run([str(find_kova_bin()), *args], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=timeout)


def write_fixture(tmp_dir: Path, rel_path: str, content: str) -> Path:
    target = tmp_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    return target


def load_json(path: Path, expected_schema: str | None = None) -> dict:
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    if expected_schema is not None:
        assert doc.get("schema") == expected_schema, doc
    return doc


def assert_diag_code(proc: subprocess.CompletedProcess[str], expected_code: str) -> None:
    assert proc.returncode != 0, (proc.returncode, proc.stdout, proc.stderr)
    combined = proc.stdout + proc.stderr
    assert expected_code in combined, combined


def assert_clean_pass(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    assert "error[" not in (proc.stdout + proc.stderr)
