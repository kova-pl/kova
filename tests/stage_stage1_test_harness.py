"""Stage the compiler sources for CMake's shared white-box test executable."""

import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main():
    root = Path(sys.argv[1])
    fixtures = [Path(path) for path in sys.argv[2:]]
    if root.exists():
        shutil.rmtree(root)
    # Qualified imports must resolve to the same compiler tree as the local
    # imports. Stage one complete source distribution for the shared build.
    shutil.copytree(ROOT / "compiler", root / "compiler")
    for tree in ("std", "runtime", "x", "core"):
        shutil.copytree(ROOT / tree, root / tree)
    sources = root / "compiler"
    for fixture in fixtures:
        shutil.copyfile(fixture, sources / fixture.name)

    # The test entry point owns main. Keep the compiler module and its imports
    # available to the test fixtures without writing into the source tree.
    compiler = sources / "kova_s1.kova"
    if not compiler.is_file():
        compiler = sources / "kova_s1.kova"
    prefix, marker, _ = compiler.read_text(encoding="utf-8").rpartition("\nfn main() -> i64 {")
    if not marker:
        raise ValueError(f"could not find the compiler entry point in {compiler}")
    compiler.write_text(prefix + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
