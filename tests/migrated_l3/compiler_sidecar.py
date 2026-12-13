"""Stage test compilers and their shared LLVM bridge."""

from pathlib import Path
import shutil
import sys


def stage_distribution_compiler(compiler: Path, root: Path) -> Path:
    """Copy the executable into the distribution whose sources it will load."""
    executable = root / "bin" / compiler.name
    executable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(compiler, executable)
    stage_shared_bridge(compiler, executable)
    return executable


def stage_shared_bridge(compiler: Path, executable: Path) -> Path | None:
    name = {
        "darwin": "libkeel_llvm_bridge.dylib",
        "win32": "keel_llvm_bridge.dll",
    }.get(sys.platform, "libkeel_llvm_bridge.so")
    destination = executable.with_name(name)
    for binary in (compiler, compiler.resolve()):
        for bridge in (binary.with_name(name), binary.parent.parent / name):
            if bridge.is_file():
                if bridge.resolve() != destination.resolve():
                    shutil.copy2(bridge, destination)
                return destination
    return None
