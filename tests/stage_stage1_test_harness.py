"""Stage the compiler sources for CMake's shared white-box test executable."""

import argparse
import re
import shutil
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cmake.prepare_stage0_std import prepare_sources, seed_compiler_source
from tests.migrated_l3.compiler_sidecar import stage_distribution_compiler


def stage_whitebox(compiler, root, checkout=ROOT):
    """Keep compiler, libraries and executable under one trusted source root."""
    root = root.resolve()
    prepare_sources(checkout, root, stage1_tests=True)
    binary = stage_distribution_compiler(compiler, root)
    # Prefer adjacent bridges, then fill in versioned or build-root libraries.
    for directory in (compiler.parent, compiler.parent.parent):
        for pattern in ("libkeel_llvm_bridge*.dylib", "libkeel_llvm_bridge*.so*", "keel_llvm_bridge*.dll"):
            for bridge in directory.glob(pattern):
                destination = binary.with_name(bridge.name)
                if bridge.is_file() and not destination.exists():
                    shutil.copy2(bridge, destination)
    env = dict(KEEL_INSTALLED_ROOT=str(root), KEEL_STD_DIR=str(root / "std"),
               KOVA_STD_DIR=str(root / "std"))
    return binary, env


def stage_models(root, checkout=ROOT):
    models = root / "tests" / "models"
    shutil.copytree(checkout / "tests" / "models", models)
    for path in models.rglob("*.kova"):
        path.write_text(seed_compiler_source(path.name, path.read_text(encoding="utf-8")), encoding="utf-8")


def stage_fixture(root, fixture, *, directory=None):
    entry = (directory or root / "compiler") / fixture.name
    entry.parent.mkdir(parents=True, exist_ok=True)
    text = seed_compiler_source(fixture.name, fixture.read_text(encoding="utf-8"))
    # The pinned collection API exposes handles instead of borrowed slices.
    if fixture.name == "pir_roundtrip_and_hash.kova":
        text = text.replace("ByteString.from_slice(raw.as_slice())", "ByteString.from_bytes(raw)")
    elif fixture.name == "mem_v051_support_matrix.kova":
        text = re.sub(r"receipt\.providers\.as_slice\(\)\[(\d+)\]", r"receipt.providers.index_get(\1)", text)
    if ".new_in(arena)" in text:
        text = re.sub(r"Vec\[(\w+)\]\.new_in\(arena\)", r"with (mem: arena) { Vec[\1].new() }", text)
    entry.write_text(text, encoding="utf-8", newline="\n")
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stage1-compiler", type=Path)
    mode.add_argument("--checkout-imports", action="store_true",
                        help="load compiler dependencies and libraries from the trusted checkout")
    parser.add_argument("--keep-main", action="store_true",
                        help="retain the compiler entry point for a staged compiler build")
    parser.add_argument("root", type=Path)
    parser.add_argument("fixtures", type=Path, nargs="*")
    args = parser.parse_args()
    root, fixtures = args.root, args.fixtures
    if root.exists():
        shutil.rmtree(root)
    sources = root / "compiler"
    if args.stage1_compiler:
        stage_whitebox(args.stage1_compiler, root)
    elif args.checkout_imports:
        # Only the test entries need writable copies. Compiler dependencies
        # also need their canonical paths for internal imports and annotations.
        sources.mkdir(parents=True)
        shutil.copyfile(ROOT / "compiler/kova_s1.kova", sources / "kova_s1.kova")
    else:
        # Preserve the complete distribution used by standalone harness callers.
        shutil.copytree(ROOT / "compiler", root / "compiler")
        for tree in ("std", "runtime", "x", "core"):
            shutil.copytree(ROOT / tree, root / tree)
    for fixture in fixtures:
        if args.stage1_compiler:
            stage_fixture(root, fixture)
        else:
            shutil.copyfile(fixture, sources / fixture.name)

    # The test entry point owns main. Keep the compiler module and its imports
    # available to the test fixtures without writing into the source tree.
    if args.keep_main:
        return
    compiler = sources / "kova_s1.kova"
    prefix, marker, _ = compiler.read_text(encoding="utf-8").rpartition("\nfn main() -> i64 {")
    if not marker:
        raise ValueError(f"could not find the compiler entry point in {compiler}")
    compiler.write_text(prefix + "\n", encoding="utf-8", newline="\n")

    if args.checkout_imports:
        local = {"kova_s1", *(fixture.stem for fixture in fixtures)}

        def qualify_import(match):
            module = match[1]
            candidate = ROOT / "compiler" / module.replace(".", "/")
            if module.split(".")[0] not in local and (
                    candidate.with_suffix(".kova").is_file() or candidate.is_dir()):
                return "import stage1." + module
            return match[0]

        for source in sources.glob("*.kova"):
            text = source.read_text(encoding="utf-8")
            text = re.sub(r"^import ([A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*)",
                          qualify_import, text, flags=re.MULTILINE)
            source.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
