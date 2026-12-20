"""Prepare source trees used by sanitizer smoke packages."""

from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]


def stage_smoke_std(destination: Path) -> Path:
    """Stage the checkout std tree with the annotations understood by v0.5.0."""
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "cmake/prepare_stage0_std.py"),
         str(REPO_ROOT), str(destination), "mem.kova"],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return destination / "std"
