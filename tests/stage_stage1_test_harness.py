"""Stage the compiler sources for CMake's shared white-box test executable."""

import argparse
import re
import shutil
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout-imports", action="store_true",
                        help="load compiler dependencies and libraries from the trusted checkout")
    parser.add_argument("root", type=Path)
    parser.add_argument("fixtures", type=Path, nargs="*")
    args = parser.parse_args()
    root, fixtures = args.root, args.fixtures
    if root.exists():
        shutil.rmtree(root)
    sources = root / "compiler"
    if args.checkout_imports:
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
        shutil.copyfile(fixture, sources / fixture.name)

    # The test entry point owns main. Keep the compiler module and its imports
    # available to the test fixtures without writing into the source tree.
    compiler = sources / "kova_s1.kova"
    prefix, marker, _ = compiler.read_text(encoding="utf-8").rpartition("\nfn main() -> i64 {")
    if not marker:
        raise ValueError(f"could not find the compiler entry point in {compiler}")
    # Remove attributes attached to the discarded main as well. Leaving
    # a dangling @allow at EOF makes the staged module fail with E0801.
    prefix = re.sub(r"(?:\n@[^\n]+)+\Z", "", prefix)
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
