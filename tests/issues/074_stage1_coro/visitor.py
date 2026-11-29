"""Run the synthetic deep tree through the checked CFG entry point."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[3]
compiler = Path(sys.argv[1] if len(sys.argv) > 1 else root / "build/keelc").resolve()
env = {**os.environ, "KEEL_STD_DIR": str(root / "std")}
with tempfile.TemporaryDirectory() as directory:
    temp = Path(directory)
    for source in [*root.glob("stage1/hir*.keel"), root / "stage1/runtime_abi.keel",
                   root / "stage1/kinds.keel"]:
        shutil.copy(source, temp)
    entry = temp / "main.keel"
    shutil.copy(Path(__file__).with_suffix(".keel"), entry)
    subprocess.run([compiler, "run", entry], env=env, cwd=temp, check=True, timeout=60)
