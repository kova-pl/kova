"""Inspect changes from the integration baseline without relying on a lane ref."""

import os
import subprocess
from pathlib import Path

# Immutable v0.4.3 integration base. Callers auditing another base can set FV_BASE_REF.
BASE_REF = "93f64074"
NATIVE_EXTENSIONS = frozenset({".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".inc"})


def changed_paths(repo_root: Path) -> list[str]:
    base = os.environ.get("FV_BASE_REF", BASE_REF)
    diff = subprocess.check_output(
        ["git", "diff", "--name-only", "-z", base, "--"], cwd=repo_root,
    )
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=repo_root,
    )
    return sorted({os.fsdecode(path) for path in (diff + untracked).split(b"\0") if path})


def native_paths(paths: list[str]) -> list[str]:
    return [path for path in paths if Path(path).suffix.lower() in NATIVE_EXTENSIONS]
