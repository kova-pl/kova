"""Stage the core sources required by the relocated SDK integration tests."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


def stage_core(root):
    core = root / "core"
    shutil.copytree(ROOT / "core", core, dirs_exist_ok=True)
    shutil.copy2(ROOT / "runtime/atomic.kova", core / "atomic.kova")


def run_extensions(work, compiler, target):
    sys.path.insert(0, str(ROOT / "tests"))
    import test_native_kova_extensions as extensions

    env = extensions.stage_distribution(work)
    distribution = work / "distribution"
    stage_core(distribution)
    relocated = extensions.stage_distribution_compiler(compiler, distribution)
    {"native": extensions.native, "wasm": extensions.wasm}[target](relocated, env, work)


def run_crypto(work, compiler, *args):
    # The crypto fixture copies std and its sibling core into a fresh prefix.
    stage_core(work)
    shutil.copytree(ROOT / "std", work / "std")
    fixture = ROOT / "tests/migrated_l3/test_relocated_crypto.py"
    subprocess.run([sys.executable, fixture, compiler, work / "std", *args], check=True)


if __name__ == "__main__":
    suite, executable, *arguments = sys.argv[1:]
    with TemporaryDirectory(
        prefix="kova-relocated-sdk-", ignore_cleanup_errors=(os.name == "nt")
    ) as directory:
        run = {"extensions": run_extensions, "crypto": run_crypto}[suite]
        run(Path(directory).resolve(), Path(executable).resolve(), *arguments)
