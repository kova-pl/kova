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


def strip_visibility_annotations(text):
    # The portable seed predates these visibility annotations. The current
    # compiler reads the original standard library and enforces them there.
    return re.sub(r'(?m)^[ \t]*@(?:doc\(hidden\)|internal|experimental\(reason: "[^"\n]*"\))[ \t]*\n', "", text)


def lower_drop_calls(text):
    # Preserve source fragments the compiler emits for the next stage.
    return re.sub(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|\.drop\(\)',
                  lambda match: ".destroy()" if match[0] == ".drop()" else match[0], text)


def seed_std_source(text):
    # Keep generic parameters and bounds on the seed's inherent impl.
    text = re.sub(r"(?m)^(impl(?:\[[^\n]*?\])?) Drop for ", r"\1 ", text)
    text = re.sub(r"(?m)^([ \t]*)(?:pub )?fn drop\(move self\)", r"\1pub fn destroy(move self)", text)
    return lower_drop_calls(strip_visibility_annotations(text))


def stage_std_source(source, destination):
    if source.suffix != ".kova":
        shutil.copy2(source, destination)
        return
    text = source.read_text(encoding="utf-8")
    # The seed understands the original keel_str_t field but lacks slice.as_ptr().
    if source.name == "bytes.kova" and source.parent.name == "bytes":
        text = text.replace("words: [3]u64,", "text: String,").replace(
            "            let words = snapshot.words[0..3]\n"
            "            let address = unsafe { builtin.addr(words.as_ptr()) }\n"
            "            return Ok(unsafe { *ptr.from_addr[*const String](address) })",
            "            return Ok(snapshot.text)",
        )
    destination.write_text(seed_std_source(text), encoding="utf-8")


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
    # The endian value types use layout witness derives introduced after the seed.
    compatible = compatible.replace("import endian\n", "")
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
            stage_std_source(path, destination)
    (args.destination / "std" / mem).write_text(seed_std_source(compatible), encoding="utf-8")

    # The compiler canonicalizes source paths to verify that bundled modules
    # belong to the selected distribution. Keep their sources inside it.
    shutil.copytree(args.source / "core", args.destination / "core")
    staged_rt = args.destination / "runtime"
    shutil.copytree(args.source / "runtime", staged_rt)
    atomic = (args.source / "bootstrap" / "stage0_atomic.kova").read_text(encoding="utf-8")
    (args.destination / "core" / "atomic.kova").write_text(atomic, encoding="utf-8")
    (staged_rt / "atomic.kova").write_text(
        atomic.replace("package core.atomic", "package rt.atomic"), encoding="utf-8",
    )
    link_source(staged_rt, args.destination / "rt")
    compiler = args.destination / "compiler"
    shutil.copytree(args.source / "compiler", compiler)
    for path in compiler.rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        if ".drop()" in source:
            path.write_text(lower_drop_calls(source), encoding="utf-8")
    # Stage-0 has single-callback effect contracts and predates I/O effect
    # checking. Stage-1 checks the complete contracts in the original sources.
    for name in ("cas_singleflight.kova", "macho_adhoc_codesign.kova"):
        path = compiler / "dev_cache" / name
        source = path.read_text(encoding="utf-8")
        path.write_text(re.sub(r"^@effects_of\([^\n]*, [^\n]*\)\n", "", source, flags=re.MULTILINE),
                        encoding="utf-8")
    # The portable seed still assigns the arena provenance to the whole
    # `with` expression after evacuate. Compute this digest in the caller's
    # arena for Stage-0. Stage-1 retains the scratch arena of the original.
    digest = compiler / "bmeta_emit.kova"
    source = digest.read_text(encoding="utf-8")
    digest.write_text(source.replace(
        "    let scratch = ArenaMgr.create(9223372036854775807)\n"
        "    defer scratch.destroy()\n"
        "    return with (mem: scratch) {\n"
        "        scratch.evacuate(bmeta_shared_body_digest_impl(st, index, root))\n"
        "    }",
        "    return bmeta_shared_body_digest_impl(st, index, root)",
    ), encoding="utf-8")
    # As with the digest above, Stage-0 misattributes the evacuated result.
    # Parse into the declaration arena when building with the portable seed.
    contracts = compiler / "hir_contracts.kova"
    source = contracts.read_text(encoding="utf-8")
    original = (
        "    let checked = with (mem: fn_hir_arena) {\n"
        "        let value = hir_contract_parse(parsing, hir_contract_capture(), first, end, name)\n"
        "        fn_hir_arena.evacuate(value)\n"
        "    }"
    )
    if source.count(original) != 1:
        raise ValueError("expected one hir contract arena expression")
    contracts.write_text(source.replace(
        original,
        "    let checked = hir_contract_parse(parsing, hir_contract_capture(), first, end, name)",
    ), encoding="utf-8")
    link_source(compiler, args.destination / "stage1")


if __name__ == "__main__":
    main()
