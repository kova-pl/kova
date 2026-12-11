"""Stage the source layout and std.mem providers understood by Stage-0."""

import argparse
import re
import shutil
from pathlib import Path


def link_source(source, destination):
    is_directory = source.is_dir()
    try:
        destination.symlink_to(source, target_is_directory=is_directory)
    except OSError:
        if is_directory:
            shutil.copytree(source, destination)
        else:
            shutil.copy2(source, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("mem_source", choices=("mem.keel", "mem.kova"))
    parser.add_argument("--seed", action="store_true")
    args = parser.parse_args()
    standard = args.source / "std"
    mem = Path("mem") / args.mem_source
    compatible = re.sub(
        r"^impl MemManager for (?:BudgetArenaMgr|GenPool64Mgr) \{\n.*?^\}\n",
        "",
        (standard / mem).read_text(encoding="utf-8"),
        flags=re.MULTILINE | re.DOTALL,
    )
    # The bootstrap compiler only uses the core memory managers. Its loader
    # cannot resolve the bundled core.obs modules behind the lease re-export.
    compatible = compatible.replace("import foreign_lease\n", "")
    compatible = compatible.replace("import core.atomic.", "import rt.atomic.")
    if args.destination.exists():
        shutil.rmtree(args.destination)
    shutil.copytree(standard, args.destination / "std")
    (args.destination / "std" / mem).write_text(compatible, encoding="utf-8")
    if args.seed:
        link_source(args.source / "core", args.destination / "core")
        # Portable seeds predate root-level core modules. Keep their atomic
        # implementation at rt.atomic without changing the working source tree.
        staged_rt = args.destination / "rt"
        staged_rt.mkdir()
        for source in (args.source / "runtime").iterdir():
            if source.name != "atomic.keel":
                link_source(source, staged_rt / source.name)
        atomic = (args.source / "core" / "atomic.keel").read_text(encoding="utf-8")
        (staged_rt / "atomic.keel").write_text(
            atomic.replace("package core.atomic", "package rt.atomic"), encoding="utf-8",
        )
        link_source(args.source / "runtime", args.destination / "runtime")
        link_source(args.source / "compiler", args.destination / "stage1")
        link_source(args.source / "compiler", args.destination / "compiler")


if __name__ == "__main__":
    main()
