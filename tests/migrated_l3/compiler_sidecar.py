"""Stage a compiler's shared LLVM bridge beside a test executable."""

from pathlib import Path
import shutil
import sys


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
