#!/usr/bin/env python3
"""Build and execute native and freestanding Wasm with the Release compiler."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, required=True)
    parser.add_argument("--node", required=True)
    args = parser.parse_args()
    compiler = args.keelc.resolve(strict=True)
    suite = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="keel-dwu-022-") as directory:
        work = Path(directory)
        environment = dict(os.environ, TMPDIR=directory, TMP=directory, TEMP=directory,
                           KEEL_GLOBAL_CACHE_DIR=str(work / "global-cache"),
                           KEEL_LOCAL_CACHE_DIR=str(work / "local-cache"))
        for name, target in (("host", None), ("module.wasm", "wasm32-unknown-unknown")):
            output = work / (name + (".exe" if os.name == "nt" and target is None else ""))
            command = [str(compiler), "build", str(suite / "smoke.keel"), "--release", "-o", str(output)]
            if target:
                command.append("--target=" + target)
            subprocess.run(command, cwd=work, env=environment, check=True, timeout=120)
            if target:
                if output.read_bytes()[:8] != b"\0asm\x01\0\0\0":
                    raise RuntimeError("compiler did not emit a Wasm v1 module")
                subprocess.run([args.node, str(suite / "run_wasm.mjs"), str(output)],
                               cwd=work, env=environment, check=True, timeout=30)
            else:
                result = subprocess.run([str(output)], cwd=work, env=environment, timeout=30)
                if result.returncode != 21:
                    raise RuntimeError(f"native smoke returned {result.returncode}, expected 21")


if __name__ == "__main__":
    main()
