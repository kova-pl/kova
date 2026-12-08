"""Resolve the public Stage-1 compiler used by verification harnesses."""

import os
import shutil
from pathlib import Path


def find_kova(repo_root: Path) -> Path:
    override = os.environ.get("KOVA")
    if override:
        executable = shutil.which(override)
        if executable is None:
            raise FileNotFoundError(f"KOVA is not executable: {override}")
        return Path(executable).resolve()

    name = "kova.exe" if os.name == "nt" else "kova"
    build = repo_root / "build"
    builds = [build / name, *sorted(build.glob(f"*/{name}"))]
    local = [path for path in builds if path.is_file() and os.access(path, os.X_OK)]
    if len(local) == 1:
        return local[0].resolve()
    if len(local) > 1:
        raise FileNotFoundError("Multiple local kova builds found. Set KOVA to the compiler to test.")

    executable = shutil.which("kova")
    if executable is None:
        raise FileNotFoundError("Build kova or set KOVA to its executable path.")
    return Path(executable).resolve()
