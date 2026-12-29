"""Run VT-1 against a built native runtime and its matching compiler."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True, timeout=240)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--c-only", action="store_true")
    args = parser.parse_args()
    build = args.build.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="vt-runtime-") as folder:
        for source in (HERE / "executor.c", HERE / "progress.c", HERE / "trap_regs.c",
                       ROOT / "runtime/coro/tests/stackless_affinity.c"):
            binary = Path(folder) / source.stem
            flags = []
            if source.stem == "executor" and sys.platform != "darwin":
                flags = ["-Wl,--wrap=" + name for name in ("malloc", "calloc", "realloc")]
            run(os.environ.get("CC", "cc"), "-std=c11", "-O2", "-Wall", "-Wextra",
                "-pthread", "-I", ROOT / "runtime/abi/include", source,
                build / "libkova_rt.a", build / "libkova_rt_core.a", build / "libkova_crypto_rt.a",
                *flags, "-o", binary)
            run(binary)
        if not args.c_only:
            compiler = build / "kova"
            owner = Path(folder) / "owner"
            run(compiler, "build", HERE / "owner.kova", "--coro-mode=stackless",
                "--verify-llvm", "--opt=2", "-o", owner)
            run(owner)


if __name__ == "__main__":
    main()
