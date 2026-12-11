"""Combine native runtime objects into the SDK's libkeel_rt.a."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def archive_tool(build):
    cache = build / "CMakeCache.txt"
    if cache.is_file():
        for line in cache.read_text(encoding="utf-8").splitlines():
            if line.startswith("KEEL_WASM_AR:FILEPATH="):
                tool = Path(line.split("=", 1)[1])
                if tool.is_file():
                    return str(tool)
    for name in ("llvm-ar", "llvm-ar-23"):
        if tool := shutil.which(name):
            return tool
    raise SystemExit("llvm-ar is required to combine the native SDK runtime archives")


def combine(build, runtime, core):
    # Short relative MRI paths also work when the build or SDK path contains spaces.
    with tempfile.TemporaryDirectory(dir=runtime.parent) as directory:
        work = Path(directory)
        shutil.copyfile(runtime, work / "native.a")
        shutil.copyfile(core, work / "core.a")
        subprocess.run(
            [archive_tool(build), "-M"],
            input="CREATE combined.a\nADDLIB native.a\nADDLIB core.a\nSAVE\nEND\n",
            cwd=work,
            text=True,
            check=True,
        )
        combined = work / "combined.a"
        combined.chmod(0o644)
        combined.replace(runtime)


if __name__ == "__main__":
    combine(*(Path(argument).resolve() for argument in sys.argv[1:]))
