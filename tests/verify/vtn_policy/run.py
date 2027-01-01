"""Exercise the stackless public policy API against a matching native build."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def main():
    build = Path(sys.argv[1]).resolve(strict=True)
    compiler = os.environ.get("KOVA_BIN", build / "kova")
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
               KOVA_RT_LIB=str(build / "libkova_rt.a"))
    with tempfile.TemporaryDirectory(prefix="vtn-policy-") as folder:
        binary = Path(folder) / "policy"
        subprocess.run([compiler, "build", HERE / "main.kova", "--coro-mode=stackless",
                        "--verify-llvm", "--opt=2", "-o", binary],
                       cwd=ROOT, env=env, check=True, timeout=240)
        subprocess.run([binary], cwd=ROOT, check=True, timeout=45)


if __name__ == "__main__":
    main()
