"""Stage the source layout and contracts understood by Stage-0."""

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
    parser.add_argument("mem_source", choices=("mem.kova",))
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
    tier0 = args.source / "cmake/std_bootstrap_tier0.txt"
    for entry in tier0.read_text(encoding="utf-8").splitlines():
        source = args.source / entry
        files = source.rglob("*") if source.is_dir() else (source,)
        for path in files:
            if path.suffix not in (".kova", ".bmeta", ".comptime"):
                continue
            destination = args.destination / path.relative_to(args.source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
    (args.destination / "std" / mem).write_text(compatible, encoding="utf-8")

    # The seed predates layout witness derives. The endian wrappers are not used
    # by the compiler; the current frontend checks their full declarations.
    endian = args.destination / "std" / "mem" / "endian.kova"
    endian.write_text(
        endian.read_text(encoding="utf-8").replace(
            "@derive(BitwiseCopy, AnyBitPattern, NoPadding)\n", ""
        ),
        encoding="utf-8",
    )

    link_source(args.source / "core", args.destination / "core")
    # The seed and the prebuilt Stage-0 authorize atomic intrinsics in rt.atomic.
    staged_rt = args.destination / "runtime"
    staged_rt.mkdir()
    for source in (args.source / "runtime").iterdir():
        if source.name != "atomic.kova":
            link_source(source, staged_rt / source.name)
    atomic = (args.source / "core" / "atomic.kova").read_text(encoding="utf-8")
    # Older bootstrap compilers classify unannotated foreign atomics as I/O.
    # This compatibility annotation is confined to the generated Stage-0 copy;
    # the current compiler models these intrinsics as non-I/O without claiming
    # their memory operations are pure.
    atomic = atomic.replace('extern "C" fn __kovar_llvm_atomic_',
                            '@pure\nextern "C" fn __kovar_llvm_atomic_')
    (staged_rt / "atomic.kova").write_text(
        atomic.replace("package core.atomic", "package rt.atomic"), encoding="utf-8",
    )
    link_source(staged_rt, args.destination / "rt")
    compiler = args.destination / "compiler"
    shutil.copytree(args.source / "compiler", compiler)
    # Stage-0 has single-callback effect contracts and predates I/O effect
    # checking. Stage-1 checks the complete contracts in the original sources.
    for name in ("cas_singleflight.kova", "macho_adhoc_codesign.kova"):
        path = compiler / "dev_cache" / name
        source = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r"^@effects_of\([^\n]*, [^\n]*\)\n", "", source, flags=re.MULTILINE),
                        encoding="utf-8")
    link_source(compiler, args.destination / "stage1")


if __name__ == "__main__":
    main()
