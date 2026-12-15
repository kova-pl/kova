"""Stage the source layout and contracts understood by Stage-0."""

import argparse
import re
import shutil
import zipfile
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


def stage_std_source(source, destination, *, portable_seed):
    if source.suffix != ".kova":
        shutil.copy2(source, destination)
        return
    text = source.read_text(encoding="utf-8")
    if source.parts[-2:] == ("collections", "collections.kova"):
        text = text.replace("    fn hash(self) -> i64 { return unsafe { keel_collection_hash_string",
                            "    pub fn hash(self) -> i64 { return unsafe { keel_collection_hash_string")
    if source.parts[-2:] == ("fmt", "fmt.kova"):
        text += "\nimpl Buf { pub fn destroy(self) -> void { self.close() } }\n"
    # The seed understands the original keel_str_t field but lacks slice.as_ptr().
    if portable_seed and source.name == "bytes.kova" and source.parent.name == "bytes":
        text = text.replace("words: [3]u64,", "text: String,").replace(
            "            let words = snapshot.words[0..3]\n"
            "            let address = unsafe { builtin.addr(words.as_ptr()) }\n"
            "            return Ok(unsafe { *ptr.from_addr[*const String](address) })",
            "            return Ok(snapshot.text)",
        )
    destination.write_text(seed_std_source(text), encoding="utf-8")


def seed_compiler_source(name, text):
    text = lower_drop_calls(text).replace("Bytes.try_with_capacity(", "Bytes.owned_with_capacity(")
    # The pinned Stage-0 memory module takes integer arena budgets.
    text = re.sub(r"(ArenaMgr\.(?:create|try_create)\()ByteSize\.b\((\w+)\)\)", r"\1\2)", text)
    text = text.replace("import std.mem.{ByteSize, ArenaMgr", "import std.mem.{ArenaMgr")
    # The pinned TCP framing API also uses an integer byte limit.
    if name == "persistent_test_host.kova":
        text = text.replace("let limit = ByteSize.b(builtin.bitcast[u64](TEST_HOST_MAX_FRAME))",
                            "let limit = TEST_HOST_MAX_FRAME")
    # The portable seed's pinned Cmd still takes literal milliseconds.
    text, lowered = re.subn(r"\.timeout\(Duration\.from_ms\(([0-9_]+)\)\)", r".timeout_ms(\1)", text)
    if lowered and text.count("Duration") == 1:
        text = text.replace("import std.time.{Duration}\n", "")
    # The handle-based constructors are fallible. Keep each caller's error type.
    if "Bytes.new()" in text:
        constructor = {
            "build_dag.kova": 'Bytes.create() catch { assert_msg(false, "out of memory"); return build_bytes() }',
            "direct_wasm32.kova": 'Bytes.create() catch { return Err("cannot allocate Wasm function") }',
            "host_debug_format.kova": 'Bytes.create() catch { return Err("cannot write " + path) }',
            "obs_server.kova": "Bytes.create() catch { return None }",
            "table_derive_json.kova": "Bytes.create() catch error { return Err(JsonTableError.Storage(error)) }",
            "wasm32_direct_emitter.kova": "try Bytes.create()",
            "lkp_to_pir.kova": "Bytes.create() catch { return Err(PirError.OutOfMemory) }",
            "pir_printer.kova": "Bytes.create() catch { return Err(PirError.OutOfMemory) }",
            "pir_model.kova": "Bytes.owned_with_capacity(0) catch { return Err(PirError.OutOfMemory) }",
        }[name]
        text = text.replace("Bytes.new()", constructor)
    # Legacy lookups return values directly instead of one-element slices.
    if name in ("host_cache_gc.kova", "host_driver_tools.kova", "direct_wasm32.kova"):
        text = re.sub(r"\b(count|info|next|blob|file|index)\[0\]", r"\1", text)
    if name in ("host_cache_gc.kova", "direct_wasm32.kova", "wasm32_direct_emitter.kova"):
        text = text.replace(".as_slice()", "")
        text = re.sub(r"\[\](Wasm\w+)", r"Vec[\1]", text)
        text = re.sub(r"\b(actions_view|actions|known|params|results|functions|extra_types|signatures)\[(\w+)\]",
                      r"\1.index_get(\2)", text)
    if name == "obs_client.kova":
        # The seed's Bytes and Vec are shared handles rather than slice owners.
        text = re.sub(r"for (\w+) in ([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.as_slice\(\) \{",
                      lambda m: (f"for obs_index_{m[1]} in 0..{m[2]}.len() {{ "
                                 + ("" if m[1] == "_" else f"let {m[1]} = {m[2]}.index_get(obs_index_{m[1]}); ")),
                      text)
        text = text.replace(".as_slice()", "").replace(".slice_copy(", ".slice_owned(")
        text = text.replace("[]u8", "Bytes").replace("[]String", "Vec[String]").replace("[]ObsEvent", "Vec[ObsEvent]")
        text = text.replace("bytes[offset + i]", "(bytes.at(offset + i) ?? 0)")
        text = text.replace("bytes[i]", "(bytes.at(i) ?? 0)")
        text = text.replace("rows[offset + i]", "rows.index_get(offset + i)")
        text = text.replace("events[i]", "events.index_get(i)")
        text = re.sub(r"(client\.(?:slices|captures))\[i\]", r"\1.index_get(i)", text)
    if name == "host_obs_cli.kova":
        # Empty redaction paths remain a slice, built from a fixed array.
        text = text.replace('let paths = Vec[String].new(); defer paths.destroy()', 'let paths = [""]')
        text = text.replace("paths.as_slice()", "paths[0..0]")
        text = text.replace(".as_slice()", "")
    if name == "obs_mtls.kova":
        text = text.replace(".as_slice()", "")
        text = text.replace("wire.try_reserve(builtin.lossy_to[usize](length))", "wire.reserve(length)")
    if name == "engine.kova":
        text = text.replace("let slot = item.value[0]", "let slot = item.value")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("mem_source", choices=("mem.kova",))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--stage1-tests", action="store_true",
                      help="use the pinned compiler library with Stage-1 ABI checks")
    mode.add_argument("--portable-seed", action="store_true",
                      help="apply compatibility transformations for the portable seed")
    args = parser.parse_args()
    prepare_sources(args.source, args.destination, args.mem_source,
                    portable_seed=args.portable_seed, stage1_tests=args.stage1_tests)


def prepare_sources(checkout, root, mem_source="mem.kova", *, portable_seed=False, stage1_tests=False):
    root = root.resolve()
    pinned = portable_seed or stage1_tests
    mem = Path("mem") / mem_source
    if root.exists():
        shutil.rmtree(root)
    tier0 = checkout / "cmake/std_bootstrap_tier0.txt"
    for entry in tier0.read_text(encoding="utf-8").splitlines():
        source = checkout / entry
        files = source.rglob("*") if source.is_dir() else (source,)
        for path in files:
            if path.suffix not in (".kova", ".bmeta", ".comptime"):
                continue
            destination = root / path.relative_to(checkout)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if pinned:
                stage_std_source(path, destination, portable_seed=portable_seed)
            else:
                shutil.copy2(path, destination)
    if pinned:
        # The compiler still relies on shared, handle-backed Vec/Bytes and map
        # values. The seed cannot instantiate their affine replacements. Pin only
        # the affected Tier-0 sources, including pre-scoped locks and task wrappers.
        # Rebuild with git archive --format=zip using the archive comment (commit)
        # and its .kova member names. No Git history is required at build time.
        with zipfile.ZipFile(checkout / "cmake/stage0_std.zip") as archive:
            for entry in archive.namelist():
                if not entry.endswith(".kova"):
                    continue
                # Whitebox fixtures use OsFs with the pinned io.Writer and Bytes APIs.
                if entry.startswith("std/fs/") and not stage1_tests:
                    continue
                path = Path(archive.extract(entry, root))
                stage_std_source(path, path, portable_seed=portable_seed)
        compatible = re.sub(
            r"^impl MemManager for (?:BudgetArenaMgr|GenPool64Mgr) \{\n.*?^\}\n",
            "",
            (root / "std" / mem).read_text(encoding="utf-8"),
            flags=re.MULTILINE | re.DOTALL,
        )
        # The pinned memory module still carries the retired manager and its FFI.
        compatible = re.sub(
            r'^extern "C" fn keel_local_gc_create\(.*?^impl LocalGcMgr \{\n.*?^\}\n\n',
            "", compatible, flags=re.MULTILINE | re.DOTALL,
        )
        # The endian value types use layout witness derives introduced after the seed.
        compatible = compatible.replace("import endian\n", "")
        compatible = compatible.replace("import core.atomic.", "import rt.atomic.")
        (root / "std" / mem).write_text(compatible, encoding="utf-8")

    # The compiler canonicalizes source paths to verify that bundled modules
    # belong to the selected distribution. Keep their sources inside it.
    shutil.copytree(checkout / "core", root / "core")
    staged_rt = root / "runtime"
    shutil.copytree(checkout / "runtime", staged_rt)
    if pinned and not stage1_tests:
        atomic = (checkout / "bootstrap" / "stage0_atomic.kova").read_text(encoding="utf-8")
        # Support both distribution-root and std-root Stage-0 lookups.
        for base in (root, root / "std"):
            (base / "core").mkdir(exist_ok=True)
            (base / "core/atomic.kova").write_text(atomic, encoding="utf-8")
        (staged_rt / "atomic.kova").write_text(
            atomic.replace("package core.atomic", "package rt.atomic"), encoding="utf-8",
        )
    link_source(staged_rt, root / "rt")
    compiler = root / "compiler"
    shutil.copytree(checkout / "compiler", compiler)
    if pinned:
        for path in compiler.rglob("*.kova"):
            source = path.read_text(encoding="utf-8")
            compatible = seed_compiler_source(path.name, source)
            if stage1_tests and path.name == "driver_diag_agent.kova":
                # Avoid keeping an array iterator borrow live across group formatting (E0912).
                compatible = compatible.replace("for include_lines in [true, false] {",
                                                "for attempt in 0..2 {\n            let include_lines = attempt == 0")
            if compatible != source:
                path.write_text(compatible, encoding="utf-8")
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
    link_source(compiler, root / "stage1")


if __name__ == "__main__":
    main()
