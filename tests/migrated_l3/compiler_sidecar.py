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
    bridge = compiler.with_name(name)
    destination = executable.with_name(name)
    if not bridge.is_file():
        return None
    if bridge.resolve() != destination.resolve():
        shutil.copy2(bridge, destination)
    return destination
