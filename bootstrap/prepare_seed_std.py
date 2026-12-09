"""Stage the stdlib for the portable seed's older MemManager allowlist."""

from pathlib import Path
import re
import shutil
import sys


def main():
    source, destination, stamp = map(Path, sys.argv[1:])
    mem = Path("mem/mem.kova")
    if not (source / mem).is_file():
        mem = mem.with_suffix(".keel")
    # The compiler never instantiates either provider. The freshly built
    # compiler uses the complete stdlib when it builds runtime-core.
    compatible = re.sub(
        r"^impl MemManager for (?:BudgetArenaMgr|GenPool64Mgr) \{\n.*?^\}\n",
        "",
        (source / mem).read_text(encoding="utf-8"),
        flags=re.MULTILINE | re.DOTALL,
    )
    if destination.is_symlink():
        destination.unlink()
    elif destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    (destination / mem).write_text(compatible, encoding="utf-8")
    stamp.touch()


if __name__ == "__main__":
    main()
