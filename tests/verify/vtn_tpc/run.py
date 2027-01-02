"""Exercise the public shard API and both Send boundaries with the native runtime."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def main(build):
    compiler = Path(os.environ.get("KOVA_BIN", build / "kova")).resolve(strict=True)
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
               KOVA_RT_LIB=str(build / "libkova_rt.a"), KOVA_CGU_JOBS="2")
    with tempfile.TemporaryDirectory(prefix="vtn-tpc-") as tmp:
        for source in (HERE / "owner.kova", HERE / "disposal/main.kova"):
            exe = Path(tmp) / source.stem
            subprocess.run([compiler, "build", source, "--coro-mode=stackless",
                            "--verify-llvm", "--opt=2", "-o", exe],
                           check=True, timeout=240, cwd=ROOT, env=env)
            subprocess.run([exe], check=True, timeout=240, cwd=ROOT, env=env)
    for case in ("reject", "reject_job"):
        result = subprocess.run([compiler, "check", HERE / case / "local.kova"],
                                capture_output=True, text=True, timeout=240, cwd=ROOT, env=env)
        output = result.stdout + result.stderr
        if result.returncode == 0 or "E0729" not in output or "send once fn" not in output:
            raise AssertionError(f"{case} expected a Send diagnostic\n{output}")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
