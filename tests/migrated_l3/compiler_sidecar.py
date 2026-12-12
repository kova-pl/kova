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


def stage_compiler(compiler: Path, distribution: Path) -> Path:
    """Place the compiler beside the fixture's bundled source trees."""
    bin_dir = distribution / "bin"
    bin_dir.mkdir()
    staged = Path(shutil.copy2(compiler, bin_dir))
    stage_shared_bridge(compiler, staged)
    return staged
