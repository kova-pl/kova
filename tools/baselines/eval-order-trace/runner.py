"""Collect observations without applying draft language rules."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/cli/eval-order-trace"
MODES = {"Debug": "-O0", "Release": "--release"}


def run(command):
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)


def collect(compiler):
    observations = {}
    with tempfile.TemporaryDirectory() as directory:
        for mode, flag in MODES.items():
            observations[mode] = {}
            for case in ("comptime", "runtime", "guard", "trap"):
                binary = Path(directory) / (case + (".exe" if os.name == "nt" else ""))
                build = run([compiler, "build", FIXTURES / f"{case}.kova", flag, "-o", binary])
                if build.returncode:
                    raise RuntimeError(f"{mode}/{case}: {build.stdout}{build.stderr}")
                result = run([binary])
                observations[mode][case] = {
                    "exit": result.returncode,
                    "events": result.stdout.splitlines(),
                    "stderr": result.stderr,
                }
    return observations


if __name__ == "__main__":
    print(json.dumps(collect(sys.argv[1]), indent=2))
