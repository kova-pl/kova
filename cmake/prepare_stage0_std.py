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


def strip_stage0_lang_annotations(text):
    # Pre-M26 Stage-0 bootstrap compilers predate `@lang("...")` and
    # `@trusted_sync`. Strip them only in the Stage-0 staging copy; Stage-1
    # reads the original standard library with these markers intact.
    return re.sub(r'(?m)^[ \t]*@(?:lang\("[^"\n]*"\)|trusted_sync)[ \t]*\n', "", text)


def strip_stage0_policy_annotations(text):
    # The published v0.5.0 seed does not know these policy rules. Stage-1
    # continues to read the original annotations and enforce the rules.
    return re.sub(r'(?m)^[ \t]*@(?:allow|warn|deny)\([^)\n]*W(?:1001|1210)[^)\n]*\)[ \t]*\n?', "", text)


def strip_visibility_annotations(text):
    # The portable seed predates these visibility annotations. The current
    # compiler reads the original standard library and enforces them there.
    text = strip_stage0_lang_annotations(text)
    return strip_stage0_policy_annotations(re.sub(r'(?m)^[ \t]*@(?:doc\(hidden\)|internal|experimental\(reason: "[^"\n]*"\))[ \t]*\n', "", text))


def rewrite_stage0_cfg_predicates(text):
    # The published Stage-0 seed recognizes target_os and target_arch. Keep
    # current source semantics while lowering the target_family spelling.
    for old, new in (
        ('target_family: "wasm"', 'target_arch: "wasm32"'),
        ('target_family: "native"', 'not(target_arch: "wasm32")'),
        ('target_family: "unix"', 'not(target_os: "windows")'),
        ('"target_family"', '"target_" + "family"'),
    ):
        text = text.replace(old, new)
    return text


def lower_repr_align(text):
    # The portable seed (v0.4.5) predates combined `@repr(.c, align: N)` and
    # `@repr(align: N)`. Stage-1 compiles the original runtime sources directly.
    text = re.sub(
        r"(?m)^([ \t]*)@repr\(\.c,\s*align:\s*(\d+)\)[ \t]*$",
        r"\1@repr(.c)\n\1@align(\2)",
        text,
    )
    return re.sub(
        r"(?m)^([ \t]*)@repr\(align:\s*(\d+)\)[ \t]*$",
        r"\1@align(\2)",
        text,
    )


def lower_drop_calls(text):
    # Preserve source fragments the compiler emits for the next stage.
    return re.sub(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|\.drop\(\)',
                  lambda match: ".destroy()" if match[0] == ".drop()" else match[0], text)


def seed_std_source(text):
    # Keep generic parameters and bounds on the seed's inherent impl.
    text = re.sub(r"(?m)^(impl(?:\[[^\n]*?\])?) Drop for ", r"\1 ", text)
    text = re.sub(r"(?m)^([ \t]*)(?:pub )?fn drop\(move self\)", r"\1pub fn destroy(move self)", text)
    return lower_drop_calls(strip_visibility_annotations(rewrite_stage0_cfg_predicates(text)))


# Only the portable compiler lacks the NoDrop bound. Match the declaration
# and its SDK path so unrelated trait contracts and comments survive staging.
SEED_NODROP_TRAITS = {
    "std/mem/mem.kova": ("MemManager", "MemPolicy"),
    "std/err/err.kova": ("IsolationBody",),
    "std/collections/resource.kova": ("CollectionResourceSink",),
    "std/obs/logging/output.kova": ("LogLayout", "LogSink"),
    "std/obs/logging/logger.kova": ("LogContextSource",),
}


def stage_std_source(source, destination):
    if source.suffix != ".kova":
        shutil.copy2(source, destination)
        return
    text = source.read_text(encoding="utf-8")
    for sdk_path, traits in SEED_NODROP_TRAITS.items():
        if source.match(sdk_path):
            for trait in traits:
                text = re.sub(rf"(?m)^((?:pub )?trait {trait}): NoDrop \{{$", r"\1 {", text)
            break
    if source.parts[-2:] == ("collections", "collections.kova"):
        text = text.replace("    fn hash(self) -> i64 { return unsafe { keel_collection_hash_string",
                            "    pub fn hash(self) -> i64 { return unsafe { keel_collection_hash_string")
    if source.parts[-2:] == ("fmt", "fmt.kova"):
        text += "\nimpl Buf { pub fn destroy(self) -> void { self.close() } }\n"
    # The seed understands the original keel_str_t field but lacks slice.as_ptr().
    if source.name == "bytes.kova" and source.parent.name == "bytes":
        text = text.replace("words: [3]u64,", "text: String,").replace(
            "            let words = snapshot.words[0..3]\n"
            "            let address = unsafe { builtin.addr(words.as_ptr()) }\n"
            "            return Ok(unsafe { *ptr.from_addr[*const String](address) })",
            "            return Ok(snapshot.text)",
        )
    destination.write_text(seed_std_source(text), encoding="utf-8")


# The portable library already has handle-backed manifests. No conversion
# to compiler tables is needed until Stage-1 reads the current std.
SEED_MANIFEST_NAMES = {
    "DomainBuildManifest": "BuildManifest",
    "DomainWorkspace": "WorkspaceManifest",
    "DomainDependency": "ManifestDependency",
    "DomainDocument": "ModKovaManifest",
    "DomainLint": "ManifestLint",
    "domain_manifest_new": "manifest_new",
    "domain_manifest_cpu": "manifest_cpu",
    "domain_dependency_release": "manifest_dependency_destroy",
    "domain_manifest_release": "build_manifest_destroy",
    "domain_workspace_release": "workspace_manifest_destroy",
    "domain_document_release": "mod_kova_manifest_destroy",
    "domain_parse_manifest": "parse_manifest",
    "domain_parse_document": "parse_mod_kova",
    "domain_inherit": "inherit_workspace_dependency",
    "domain_path_excluded": "workspace_path_excluded",
    "domain_path_segments": "workspace_path_segments",
    "domain_host_allowed": "workspace_host_build_allowed",
}


def seed_project_storage(text):
    if "import stage1.storage.manifest." not in text:
        return text

    def original_import(match):
        names = [n.strip() for n in match[1].split(",") if n.strip() != "freeze_manifest"]
        prefix = "std.sys.workspace"
        if all(n in ("domain_path_excluded", "domain_path_segments", "domain_host_allowed") for n in names):
            prefix += ".governance"
        return "import " + prefix + ".{" + ", ".join(SEED_MANIFEST_NAMES[n] for n in names) + "}"

    text = re.sub(r"(?m)^import stage1\.storage\.manifest\.\{([^}]+)\}$", original_import, text)
    text = text.replace("freeze_manifest(move raw)", "raw")
    return re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*|\b\w+\b',
                  lambda m: SEED_MANIFEST_NAMES.get(m[0], m[0]), text)


def seed_storage_seal(text):
    # The pinned Vec owns its private buffer header in std.collections. Compile
    # the very same synchronous hash code alongside it in the temporary seed
    # tree. Do not export a data pointer or change the installed library.
    text = rewrite_stage0_cfg_predicates(text)
    first = text.index('@cfg(not(target_arch: "wasm32"))\nextern "C" fn keel_host_sha256')
    wasm = text.index('@cfg(target_arch: "wasm32")', first)
    shared = text.index("pub fn domain_sha256(", wasm)
    native = text[first:wasm] + text[shared:]
    return seed_compiler_source("compiler_seal.kova", (
        "package std.collections\n\nimport collections\nimport std.bytes.{Bytes}\n\n"
        + native.replace("domain_contiguous_stride[", "contiguous_stride[")
    ))


def seed_domain_storage(text):
    # Only the pinned compiler recognizes the old collection names for
    # evacuation. Its archived Vec and maps have the same header ABI.
    # Preserve diagnostic strings, emitted source, and HIR name comparisons.
    if "Domain" not in text or "package compiler.storage" in text.splitlines():
        return text
    def bytes_import(match):
        names = [n.strip() for n in match[1].split(",")]
        seal = [n for n in names if n not in ("DomainBytes", "domain_byte_string")]
        imports = ["import std.bytes.{Bytes}"] if "DomainBytes" in names else []
        if seal:
            imports.append("import std.collections.compiler_seal.{" + ", ".join(seal) + "}")
        return "\n".join(imports)

    text = re.sub(r"(?m)^import stage1\.storage\.bytes\.\{([^}]+)\}$", bytes_import, text)
    text = text.replace("domain_byte_string(", "ByteString.from_bytes(")
    names = {"DomainVec": "Vec", "DomainMap": "HashMap", "DomainSet": "HashSet", "DomainBytes": "Bytes"}
    text = re.sub(r"(?m)^import stage1\.storage\.(?:vec|map)\.\{", "import std.collections.{", text)
    return re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*|\bDomain(?:Vec|Map|Set|Bytes)\b',
                  lambda m: names.get(m[0], m[0]), text)


def seed_compiler_source(name, text):
    if name == "build_fetch.kova":
        import runpy
        text = runpy.run_path(str(Path(__file__).with_name("seed_fetch.py")))["seed_fetch_source"](text)
    text = rewrite_stage0_cfg_predicates(seed_domain_storage(seed_project_storage(text)))
    # These lint policies postdate the portable seed. Stage-1 checks the
    # annotations in the original compiler sources.
    text = strip_stage0_policy_annotations(text)
    text = lower_drop_calls(text).replace("Bytes.try_with_capacity(", "Bytes.owned_with_capacity(")
    # The pinned Stage-0 memory module takes integer arena budgets.
    text = re.sub(r"(ArenaMgr\.(?:create|try_create)\()ByteSize\.b\((\w+)\)\)", r"\1\2)", text)
    text = text.replace("import std.mem.{ByteSize, ArenaMgr", "import std.mem.{ArenaMgr")
    if name.startswith("v2_"):
        text = text.replace("limit: ByteSize", "limit: i64")
        text = text.replace("import std.mem.{ByteSize}\n", "")
        text = re.sub(r"ByteSize\.b\(([0-9_]+)\)", r"\1", text)
    # The portable Bytes handle predates DomainBytes.append_range.
    # Keep the same bounds and reserve-before-copy behavior for Stage-0.
    if name == "pir_model.kova":
        text = text.replace(
            "        return out.append_range(self.bytes, start, end)",
            """        if start < 0 || end < start || end > self.bytes.len() { return Err(BytesErr.OutOfBounds) }
        if start == end { return Ok(void) }
        try out.reserve(end - start)
        for i in start..end {
            let byte = self.bytes.at(i) ?? { return Err(BytesErr.OutOfBounds) }
            try out.push_byte(byte)
        }
        return Ok(void)""",
        )
    # The seed has the same LZ4 block format, but only its handle APIs
    # can access the payload. The slice constructor depends on a newer ABI.
    if name == "kbir_flat_snapshot.kova":
        text = text.replace("import std.mem.buffer.{buffer_slice}\n", "")
        text = text.replace("lz4_block_compress_slice, lz4_block_decompress_slice",
                            "lz4_block_compress_into, lz4_block_decompress_into")
        for source, publish, body in (
            ("input", "STATE_SCHEMA_HEADER_BYTES + written",
             "    out.set_len(STATE_SCHEMA_HEADER_BYTES)\n"
             "    lz4_block_compress_into(out, input, 0, input.len()) catch { return Err(KbirError.OutOfMemory) }"),
            ("data", "written",
             "    lz4_block_decompress_into(out, data, STATE_SCHEMA_HEADER_BYTES, data.len(), 0, 0, 0,\n"
             "        limits) catch { return Err(KbirError.InvalidLayout) }\n"
             "    if out.len() != decoded { return Err(KbirError.InvalidLayout) }"),
        ):
            start = f"    let src = unsafe {{ builtin.lossy_to[i64](builtin.addr({source}.as_mut_ptr())) }}"
            end = f"    out.set_len({publish})"
            first = text.index(start)
            last = text.index(end, first) + len(end)
            text = text[:first] + body + text[last:]
    if name == "host_platform_governance.kova":
        text = text.replace('cmd.env("CI", "true")', "cmd")
    # The seed cannot track evacuation of nested diagnostic snapshots.
    if name == "kova_s1_driver.kova":
        text = text.replace("let frontend = ArenaMgr.unbounded()\n    ", "")
        text = re.sub(r"let snapshot = with \(mem: frontend\) \{\n        let rows = ([^\n]+)\n.*?\n    \}",
                      r"let snapshot = \1", text, flags=re.DOTALL)
        text = text.replace("    frontend.destroy()\n", "")
    # The portable seed's pinned Cmd still takes literal milliseconds.
    text, lowered = re.subn(r"\.timeout\(Duration\.from_ms\(([0-9_]+)\)\)", r".timeout_ms(\1)", text)
    if lowered and text.count("Duration") == 1:
        text = text.replace("import std.time.{Duration}\n", "")
    # The handle-based constructors are fallible. Keep each caller's error type.
    if "Bytes.new()" in text:
        constructor = {
            "autofix.kova": "Bytes.create() catch { continue }",
            "build_dag.kova": 'Bytes.create() catch { assert_msg(false, "out of memory"); return build_bytes() }',
            "direct_wasm32.kova": 'Bytes.create() catch { return Err("cannot allocate Wasm function") }',
            "doc_tags.kova": "Bytes.owned_with_capacity(0) catch { unreachable() }",
            "host_debug_format.kova": 'Bytes.create() catch { return Err("cannot write " + path) }',
            "obs_server.kova": "Bytes.create() catch { return None }",
            "kpgo_export.kova": "Bytes.owned_with_capacity(0) catch { unreachable() }",
            "kpgo_ir.kova": "Bytes.owned_with_capacity(0) catch { unreachable() }",
            "sema_json.kova": "Bytes.owned_with_capacity(0) catch { unreachable() }",
            "table_derive_json.kova": "Bytes.create() catch error { return Err(JsonTableError.Storage(error)) }",
            "wasm32_direct_emitter.kova": "try Bytes.create()",
            "lkp_to_pir.kova": "Bytes.create() catch { return Err(PirError.OutOfMemory) }",
            "pir_printer.kova": "Bytes.create() catch { return Err(PirError.OutOfMemory) }",
            "pir_model.kova": "Bytes.owned_with_capacity(0) catch { return Err(PirError.OutOfMemory) }",
            'kova_hir_pool.kova': 'Bytes.owned_with_capacity(0) catch { assert_msg(false, \"out of memory\"); unreachable() }',
            'arm64_hotpatch.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'driver_daemon.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'host_hotpatch_uds.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'dev_hotpatch_diff.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'kova_obs_sidecar.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'kova_query_build.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'kova_query_dag.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
            'kova_query_graph.kova': 'Bytes.owned_with_capacity(0) catch { unreachable() }',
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
        text = text.replace("(client.exchange)(request)", "(client.exchange)(move request)")
        text = text.replace("bytes[offset + i]", "(bytes.at(offset + i) ?? 0)")
        text = text.replace("bytes[i]", "(bytes.at(i) ?? 0)")
        text = text.replace("rows[offset + i]", "rows.index_get(offset + i)")
        text = text.replace("events[i]", "events.index_get(i)")
        text = re.sub(r"(client\.(?:slices|captures))\[i\]", r"\1.index_get(i)", text)
    if name == "selection.kova":
        # The seed aliases CmdOutput.stdout instead of returning an owned copy.
        text = text.replace("    defer names.destroy()\n", "")
        text = text.replace("names.slice_copy(", "names.slice_owned(")
    if name == "host_obs_cli.kova":
        # Preserve the portable seed's handle exchange. Only the native
        # compiler borrows the request and its payload through slices.
        text = text.replace("fn([]u8) -> Option[Bytes]", "fn(Bytes) -> Option[Bytes]")
        text = text.replace("|wire: []u8| -> Option[Bytes] {",
                            "|input: Bytes| -> Option[Bytes] {\n        let mut wire = move input")
        text = text.replace("request: []u8", "mut request: Bytes")
        text = text.replace("hoc_unix_exchange(unix_path, wire)", "hoc_unix_exchange(unix_path, mut wire)")
        text = text.replace("request.as_ptr()", "request.as_mut_ptr()").replace("wire.as_ptr()", "wire.as_mut_ptr()")
        text = text.replace("wire[OBS_WIRE_HEADER_SIZE..wire.len()]",
                            "wire.slice_owned(OBS_WIRE_HEADER_SIZE, wire.len()) catch { return None }; defer body.destroy()")
        text = text.replace("exchange(wire.as_slice())", "exchange(move wire)")
        text = text.replace(".slice_copy(", ".slice_owned(")
        # Empty redaction paths remain a slice, built from a fixed array.
        text = text.replace('let paths = Vec[String].new(); defer paths.destroy()', 'let paths = [""]')
        text = text.replace("paths.as_slice()", "paths[0..0]")
        text = text.replace(".as_slice()", "")
    if name == "obs_mtls.kova":
        text = text.replace(".as_slice()", "")
        text = re.sub(r"wire\.try_reserve\((?:builtin\.lossy_to\[usize\]\()?(length)\)?\)",
                      r"wire.reserve(\1)", text)
    if name == "engine.kova":
        text = text.replace("item.value[0]", "item.value")
        text = text.replace("driver_lint_policy_rules(rules: []String,", "driver_lint_policy_rules(rules: Vec[String],")
        for field in ("warn", "deny", "allow"):
            text = text.replace(f"policy.{field}.as_slice()", f"policy.{field}")
    return text


SEED_KEY_ADAPTER_STD_FILES = (
    "std/collections/map.kova",
    "std/collections/index_map.kova",
)

SEED_KEY_ADAPTER_COMPILER_FILES = (
    "compiler/storage/map.kova",
    "compiler/llvm_ir_analysis_types.kova",
)


def rewrite_seed_key_adapters(path):
    source = path.read_text(encoding="utf-8")
    source = source.replace("import std.cmp.{Eq}", "import std.cmp.{Eq, PartialEq}")
    source = source.replace("Eq + Hash", "PartialEq + Eq + Hash")
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)


def apply_seed_manifest_default(destination):
    workspace = destination / "std/sys/workspace/workspace.kova"
    source = workspace.read_text(encoding="utf-8")
    if "lint: None" in source:
        return
    ctor = "return BuildManifest {"
    if source.count(ctor) != 1:
        raise ValueError("expected one BuildManifest constructor in Tier 0")
    workspace.write_text(source.replace(ctor, ctor + " lint: None,"), encoding="utf-8")


def adapt_seed_tasks(directory):
    tasks = directory / "task.kova"
    source = tasks.read_text(encoding="utf-8")
    # The seed knows once and @no_suspend, but not send or scoped callable
    # types. Keep @scoped parameters and the scoped dispatch flag intact.
    source = source.replace("send @no_suspend once fn()", "@no_suspend once fn()")
    source = source.replace("scoped send once fn()", "once fn()")
    source = source.replace("send once fn()", "once fn()")
    source = source.replace("let start: send fn(i64)", "let start: fn(i64)")

    # 0.5.0 requires an explicit move on every exit. Discard the owner on
    # rejection without running the job. Do not touch the raw frame paths.
    def discard_rejected_body(match):
        return match.group().replace("return Err(SpawnErr.", "let _ = move body; return Err(SpawnErr.")

    source = re.sub(r"(?ms)^(?:fn spawn_owned(?:_always)?\(|    pub fn spawn\(self, move body:).*?^ *\}",
                    discard_rejected_body, source)
    if source.count("let _ = move body; return Err(SpawnErr.") < 4:
        raise ValueError("expected at least four rejected once jobs in std.task")

    # The 0.5.0 seed PIR lowering rewrites `TaskMgr.spawn` / `TaskScope.spawn`
    # into `__spawn_native`. Restore the pre-stackless native spawn helper in
    # the Stage-0 staging copy only; Stage-1+ uses `__spawn_stackless`.
    native_helper_anchor = "type TaskInit = extern \"C\" fn(i64, *mut void, *mut void) -> *mut void"
    native_helper_code = (
        "type NativeEntry = extern \"C\" fn(i64) -> void\n"
        "extern \"C\" fn keel_vthread_spawn_native(manager: i64, run: NativeEntry, arg: i64) -> i64\n"
        "extern \"C\" fn keel_vscope_spawn(scope: i64, run: extern \"C\" fn(*mut void, i64, *mut i64) -> i32, arg: i64) -> i32\n"
        "struct NativeTask {\n"
        "    run: NativeEntry,\n"
        "    env: i64,\n"
        "}\n"
        "fn run_native_task(address: i64) -> void {\n"
        "    defer __free_state(address)\n"
        "    let task = unsafe { ptr_load[NativeTask](address, 0) }\n"
        "    unsafe { task.run(task.env) }\n"
        "}\n"
        "fn spawn_native_task(handle: i64, scoped: bool, run: NativeEntry, env: i64, size: i64, alignment: i64) -> Result[void, SpawnErr] {\n"
        "    let mask = alignment - 1\n"
        "    let address = __alloc_state(builtin.size_of[NativeTask]() + mask + size)\n"
        "    if address == 0 { return Err(SpawnErr.Overloaded) }\n"
        "    let data = (address + builtin.size_of[NativeTask]() + mask) & ~mask\n"
        "    buffer_copy(data, env, size)\n"
        "    unsafe { ptr_store[NativeTask](address, 0, NativeTask { run: run, env: data }) }\n"
        "    let status = if scoped {\n"
        "        let child: extern \"C\" fn(*mut void, i64, *mut i64) -> i32 = |_cancel: *mut void, arg: i64, _result: *mut i64| {\n"
        "            run_native_task(arg)\n"
        "            return 0\n"
        "        }\n"
        "        unsafe { keel_vscope_spawn(handle, child, address) } as i64\n"
        "    } else {\n"
        "        let child: NativeEntry = |arg: i64| { run_native_task(arg) }\n"
        "        unsafe { keel_vthread_spawn_native(handle, child, address) }\n"
        "    }\n"
        "    if status != 0 { __free_state(address) }\n"
        "    return spawn_result(status)\n"
        "}\n\n"
    )
    if source.count(native_helper_anchor) != 1:
        raise ValueError("expected one TaskInit declaration in std.task")
    source = source.replace(native_helper_anchor, native_helper_code + native_helper_anchor, 1)

    task_mgr_anchor = "    pub fn __spawn_stackless(self, init: TaskInit, env: i64, size: i64, alignment: i64) -> Result[void, SpawnErr] {\n        return spawn_task(self.handle, false, 0, init, env, size, alignment)\n    }"
    task_mgr_native = (
        "    pub fn __spawn_native(self, run: NativeEntry, env: i64, size: i64, alignment: i64) -> Result[void, SpawnErr] {\n"
        "        return spawn_native_task(self.handle, false, run, env, size, alignment)\n"
        "    }\n\n"
    )
    if source.count(task_mgr_anchor) != 1:
        raise ValueError("expected one TaskMgr.__spawn_stackless in std.task")
    source = source.replace(task_mgr_anchor, task_mgr_native + task_mgr_anchor, 1)

    task_scope_anchor = "    pub fn __spawn_stackless(self, init: TaskInit, env: i64, size: i64, alignment: i64) -> Result[void, SpawnErr] {\n        if self.completion {"
    task_scope_native = (
        "    pub fn __spawn_native(self, run: NativeEntry, env: i64, size: i64, alignment: i64) -> Result[void, SpawnErr] {\n"
        "        return spawn_native_task(self.handle, true, run, env, size, alignment)\n"
        "    }\n\n"
    )
    if source.count(task_scope_anchor) != 1:
        raise ValueError("expected one TaskScope.__spawn_stackless in std.task")
    source = source.replace(task_scope_anchor, task_scope_native + task_scope_anchor, 1)

    with tasks.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)

    # A leading && on the next line terminates the seed's if condition.
    admission = directory / "admission.kova"
    source = admission.read_text(encoding="utf-8")
    source = source.replace("if pressure > 0\n        && state.policy.max_reclaim_backlog > 0\n        &&",
                            "if pressure > 0 && state.policy.max_reclaim_backlog > 0 &&")
    with admission.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)

    # KOV-2183B structured concurrency modules use 0.5.2 send/scoped callable
    # syntax and are not imported by Stage-0 compiler sources.
    for extra in ("join.kova", "join_set.kova", "race.kova", "supervisor.kova"):
        extra_path = directory / extra
        if extra_path.exists():
            extra_path.unlink()

    # The 0.5.0 seed predates `send once fn()` and requires explicit `move` on
    # rejected `once fn()` paths in newer std.task modules.
    for name in ("policy.kova", "shard.kova", "shard_message.kova"):
        path = directory / name
        if path.is_file():
            src = path.read_text(encoding="utf-8")
            src = src.replace("send once fn()", "once fn()")
            if name == "shard.kova":
                src = src.replace(
                    "if manager == 0 { return Err(SpawnErr.ShuttingDown) }",
                    "if manager == 0 { let _ = move body; return Err(SpawnErr.ShuttingDown) }",
                )
            with path.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(src)


def apply_seed_key_adapters(destination):
    keys = destination / "std/collections/key.kova"
    source = keys.read_text(encoding="utf-8")
    # The seed cannot validate conditional supertraits. Omit the unused
    # marker and ordering impls only in staging, keeping PartialEq bounded.
    for name in ("StableKey", "OrderedStableKey", "PairKey"):
        for trait in ("PartialOrd", "Ord"):
            pattern = rf"(?ms)^impl\[[^\n]+\] {trait} for {name}\[.*?^\}}\n"
            source, count = re.subn(pattern, "", source)
            if count != 1:
                raise ValueError(f"expected one {trait} implementation for {name}")
        marker = rf"(?m)^impl\[[^\n]+\] Eq for {name}\[[^\n]+\] \{{\}}\n"
        source, count = re.subn(marker, "", source)
        if count != 1:
            raise ValueError(f"expected one conditional Eq implementation for {name}")
    with keys.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)

    # The seed also predates the scoped callable spelling used by sort.
    maps = destination / "std/collections/map.kova"
    source = maps.read_text(encoding="utf-8")
    source, count = re.subn(r"@no_suspend scoped fn\(i64, i64, i64\)",
                            "@no_suspend fn(i64, i64, i64)", source)
    if count not in (0, 2) or source.count("@no_suspend fn(i64, i64, i64)") < 2:
        raise ValueError("expected two @no_suspend fn(i64, i64, i64) sort callbacks in std.collections.map")
    with maps.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)

    # Pre-KOV-2057 0.5.0 compilers loop monomorphizing Option/Result PartialOrd in
    # std.cmp.relations and fail conditional supertrait checks (E0723) on Vec/Hash
    # in std.collections.relations / std.hash.relations during Stage-0 staging.
    for rel in ("std/cmp/relations.kova", "std/collections/relations.kova", "std/hash/relations.kova"):
        rel_path = destination / rel
        if rel_path.is_file():
            rel_path.unlink()

    # The 0.5.0 parser cannot spell Send on a stored callback. Keep the
    # constructor's @callback_send check and adapt only the staged field.
    locks = destination / "std/sync/locks.kova"
    if locks.is_file():
        source = locks.read_text(encoding="utf-8")
        field = "    init: send fn() -> T,"
        if source.count(field) != 1:
            raise ValueError("expected one LazyLock initializer field")
        locks.write_text(source.replace(field, "    init: fn() -> T,"), encoding="utf-8")

    adapt_seed_tasks(destination / "std/task")

    # The 0.5.0 seed predates `builtin.offset_of[T](field)`. ExportLogText is
    # `@repr(.c) { len: u32, truncated: u32, bytes: [128]u8 }` (offset 8).
    obs_path = destination / "std/obs/obs.kova"
    if obs_path.is_file():
        obs_src = obs_path.read_text(encoding="utf-8")
        obs_src = obs_src.replace(
            "builtin.offset_of[ExportLogText](bytes) as usize",
            "8 as usize",
        )
        with obs_path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(obs_src)

    # The 0.5.0 seed rejects calls to non-generic `fn(mut T)` callables with
    # `[E0202] expects mut T, got T`. Neither `IsolatedObsHub.with_control` nor
    # `CtNativeIrFn` is invoked with a live callback during Stage-0 bootstrap.
    exporter_path = destination / "std/obs/exporter.kova"
    if exporter_path.is_file():
        exp_src = exporter_path.read_text(encoding="utf-8")
        exp_src = exp_src.replace(
            "pub fn with_control[R](self, f: fn(mut ObsControlPlane) -> R) -> R {\n"
            "        return self.collector.with_lock(|mut c| -> R { return f(mut c.control) })",
            "pub fn with_control[R](self, f: fn(ObsControlPlane) -> R) -> R {\n"
            "        return self.collector.with_lock(|mut c| -> R { return f(c.control) })",
        )
        with exporter_path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(exp_src)

    ct_engine_path = destination / "compiler/ct_jit/ct_engine.kova"
    if ct_engine_path.is_file():
        ct_src = ct_engine_path.read_text(encoding="utf-8")
        ct_src = ct_src.replace(
            "fn(CtIrProgram, Vec[i64], mut CtHostState,",
            "fn(CtIrProgram, Vec[i64], CtHostState,",
        )
        with ct_engine_path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(ct_src)

    # In v0.5.0, multiple `let _ = <expr>` bindings in the same function share a
    # single `_` local slot and emit invalid LLVM casts when their types differ.
    # Give each discard binding in staged `compiler/` sources a distinct name.
    discard_re = re.compile(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|\blet _ = ')
    for path in sorted((destination / "compiler").rglob("*.kova")):
        src = path.read_text(encoding="utf-8")
        if "let _ = " not in src:
            continue
        counter = [0]
        def _rename_discard(match):
            if match.group(0) != "let _ = ":
                return match.group(0)
            counter[0] += 1
            return f"let _s0_d{counter[0]} = "
        updated = discard_re.sub(_rename_discard, src)
        if updated != src:
            with path.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(updated)

    # The seed dispatches the inherited eq method only with an explicit
    # PartialEq bound. Propagate it to lia_set_union, which calls DomainSet.insert.
    for name in SEED_KEY_ADAPTER_STD_FILES + SEED_KEY_ADAPTER_COMPILER_FILES:
        rewrite_seed_key_adapters(destination / name)


def rewrite_seed_bytes_equality(destination):
    # Pre-0.5.1 compilers (both the 0.5.0 bitcode seed and the 2026-12-24
    # nightly in bootstrap.lock) give inherent Bytes.eq([]u8) and
    # PartialEq.eq(Bytes) the same canonical CBPIR name_sym ("Bytes.eq"),
    # causing CGU orphan detection to drop Bytes.$tr$PartialEq$eq$sl_sync_thunk.
    # Rename the slice overload and its staged callers in both staging modes.
    for name, call, replacement, count in (
        ("std/bytes/bytes.kova", "fn eq(self, other: []u8)", "fn eq_slice(self, other: []u8)", 1),
        ("std/fs/mem/mem.kova", ".name.eq(name.as_bytes())", ".name.eq_slice(name.as_bytes())", 1),
        ("std/compress/lz4.kova", "out.eq(expected)", "out.eq_slice(expected)", 2),
    ):
        path = destination / name
        source = path.read_text(encoding="utf-8")
        if source.count(call) != count:
            raise ValueError(f"expected {count} occurrences of {call} in {name}")
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(source.replace(call, replacement))


def rewrite_seed_0_5_0_equality(destination):
    # The 0.5.0 seed type-checks PartialEq.eq but emits a pointer-valued
    # $unresolved_call for primitive keys in both generic probe methods.
    # Use the equality operator (also the body of their PartialEq impls)
    # inside the existing short circuit so hash misses never compare keys.
    for name, call, replacement, count in (
        ("compiler/storage/map.kova", "key.eq(entry.key)", "key == entry.key", 1),
        ("std/collections/map.kova", "(*slot_ptr).key.eq(key)", "(*slot_ptr).key == key", 2),
    ):
        path = destination / name
        source = path.read_text(encoding="utf-8")
        if source.count(call) != count:
            raise ValueError(f"expected {count} occurrences of {call} in {name}")
        with path.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(source.replace(call, replacement))

    # The 0.5.0 seed lexer does not parse Rust-style suffixed integer literals
    # (e.g. `0u64`, `8u64`, `18446744073709551615u64`): it splits them into an
    # int token plus a type identifier, which lowers to `CBPIR_OP_VOID_VAL` and
    # crashes LLVM lowering. Rewrite suffixed integer literals only in staged
    # `compiler/` sources so SHA-256-bound `verify_cores/` files stay untouched.
    int_suffix_re = re.compile(
        r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|(?<![A-Za-z0-9_])([0-9][0-9_]*)([iu](?:8|16|32|64|128|size))\b'
    )
    def _rewrite_int_suffix(match):
        digits = match.group(1)
        if digits is None:
            return match.group(0)
        ty = match.group(2)
        if ty == "u64" and digits.replace("_", "") == "18446744073709551615":
            return "builtin.bitcast[u64](-1)"
        return f"({digits} as {ty})"
    for path in sorted((destination / "compiler").rglob("*.kova")):
        src = path.read_text(encoding="utf-8")
        updated = int_suffix_re.sub(_rewrite_int_suffix, src)
        if updated != src:
            with path.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(updated)

    # The 0.5.0 seed predates KOV-2139 (`@derive(Clone)` synthesis): it accepts
    # `.clone()` during typecheck but emits `$unresolved_call` in CBPIR. In
    # these four `compiler/v2/pir` modules every `.clone()` receiver is a value
    # struct with `@derive(Clone)`, so Stage-0 can copy them directly by value.
    for rel in (
        "compiler/v2/pir/def_pir.kova",
        "compiler/v2/pir/pass_contract.kova",
        "compiler/v2/pir/cgu_plan_summary.kova",
        "compiler/v2/pir/cbpir_schema_gen.kova",
    ):
        path = destination / rel
        if path.is_file():
            src = path.read_text(encoding="utf-8")
            updated = src.replace(".clone()", "")
            if updated != src:
                with path.open("w", encoding="utf-8", newline="\n") as stream:
                    stream.write(updated)

    # In v0.5.0 (prior to CBPIR_IF_INVOKE_STACKLESS), a coro package like
    # `kova_stage1` wraps closures passed to non-`@no_suspend` `fn(...)` params
    # in suspend-ABI `$sl_sync_thunk` wrappers, while non-coro split packages
    # (`stage1.session_config`, `stage1.build_cas`, etc.) lower calls to those
    # parameters using the sync ABI. Mark synchronous cross-package callback
    # parameters/fields in non-`kova_stage1` compiler packages `@no_suspend` in
    # Stage-0 staging so both sides agree on the sync closure ABI.
    sync_cb_rewrites = (
        ("compiler/session_config.kova", "lookup: fn(String) -> String", "lookup: @no_suspend fn(String) -> String"),
        ("compiler/runtime_abi.kova", "lookup: fn(String) -> String", "lookup: @no_suspend fn(String) -> String"),
        ("compiler/build_cas.kova", "execute: fn() -> Result[BuildActionOutput, String]", "execute: @no_suspend fn() -> Result[BuildActionOutput, String]"),
        ("compiler/host_test_runner.kova", "run: fn(String) -> i64", "run: @no_suspend fn(String) -> i64"),
        ("compiler/host_test_runner.kova", "out: fn(String) -> bool", "out: @no_suspend fn(String) -> bool"),
        ("compiler/host_test_runner.kova", "err: fn(String) -> bool", "err: @no_suspend fn(String) -> bool"),
        ("compiler/opt/input_discovery_index.kova", "pub list: fn(String, String, DomainVec[InputDirectoryEntry]) -> Result[bool, String]", "pub list: @no_suspend fn(String, String, DomainVec[InputDirectoryEntry]) -> Result[bool, String]"),
        ("compiler/opt/input_discovery_index.kova", "pub observe: fn(String, String) -> Result[InputFileStamp, String]", "pub observe: @no_suspend fn(String, String) -> Result[InputFileStamp, String]"),
        ("compiler/opt/input_discovery_index.kova", "pub read: fn(String, String, i64) -> Result[DomainBytes, String]", "pub read: @no_suspend fn(String, String, i64) -> Result[DomainBytes, String]"),
        ("compiler/opt/hotpatch_uds_protocol.kova", "transfer: fn(DomainBytes, bool) -> bool", "transfer: @no_suspend fn(DomainBytes, bool) -> bool"),
        ("compiler/opt/table_derive_json.kova", "field_at: fn(i64) -> JsonField", "field_at: @no_suspend fn(i64) -> JsonField"),
        ("compiler/pgo/kpgo_inspect.kova", "quote: fn(String) -> String", "quote: @no_suspend fn(String) -> String"),
        ("compiler/verify/verify_driver.kova", "file_digest: fn(String) -> String", "file_digest: @no_suspend fn(String) -> String"),
        ("compiler/verify/verify_driver.kova", "write_file: fn(String, String) -> Result[void, String]", "write_file: @no_suspend fn(String, String) -> Result[void, String]"),
        ("compiler/verify/verify_driver.kova", "read_file: fn(String) -> Result[String, String]", "read_file: @no_suspend fn(String) -> Result[String, String]"),
        ("compiler/comptime/execution.kova", "interp_fn: fn(CtInvocation, CtFuelSchedule, CtReadSetRecorder) -> CtExecutionResult", "interp_fn: @no_suspend fn(CtInvocation, CtFuelSchedule, CtReadSetRecorder) -> CtExecutionResult"),
        ("compiler/dev_cache/macho_adhoc_codesign.kova", "write_range: fn(i64, i64) -> bool", "write_range: @no_suspend fn(i64, i64) -> bool"),
        ("compiler/dev_cache/macho_adhoc_codesign.kova", "hash_range: fn(i64, i64, i64) -> bool", "hash_range: @no_suspend fn(i64, i64, i64) -> bool"),
        ("compiler/pir/hir_to_cbpir_agg.kova", "Option[fn(H2cCtx, PodBuilder, u32, TypeId) -> Result[(u32, PodBuilder), String]]", "Option[@no_suspend fn(H2cCtx, PodBuilder, u32, TypeId) -> Result[(u32, PodBuilder), String]]"),
    )
    for rel, old, new in sync_cb_rewrites:
        path = destination / rel
        if path.is_file():
            src = path.read_text(encoding="utf-8")
            if old in src:
                with path.open("w", encoding="utf-8", newline="\n") as stream:
                    stream.write(src.replace(old, new))


def stage_kova_isa_l1(source, destination):
    # Stage ONLY the closed 7-file L1 allowlist from cmake/KovaIsaBootstrapSources.cmake
    # into <destination>/x/isa so Stage-0 bootstrap compilers resolve `import x.isa.{...}`
    # without pulling L2 buffers or L3 exec_mem/linker into the compiler closure.
    allowlist_path = source / "cmake/KovaIsaBootstrapSources.cmake"
    if not allowlist_path.is_file():
        return
    names = re.findall(r'"\$\{KOVA_ISA_L1_DIR\}/([A-Za-z0-9_]+\.kova)"',
                       allowlist_path.read_text(encoding="utf-8"))
    if not names:
        raise ValueError("expected closed KOVA_ISA_L1_SOURCES entries in cmake/KovaIsaBootstrapSources.cmake")
    isa_src_dir = source / "packages/kova_isa/x/isa"
    isa_dst_dir = destination / "x/isa"
    isa_dst_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy2(isa_src_dir / name, isa_dst_dir / name)


def stage_seed_distribution(source, destination):
    for name in ("compiler", "runtime"):
        shutil.copytree(source / name, destination / name)
    stage_kova_isa_l1(source, destination)
    if (source / "CMakeLists.txt").is_file():
        shutil.copy2(source / "CMakeLists.txt", destination / "CMakeLists.txt")
    apply_seed_manifest_default(destination)
    apply_seed_key_adapters(destination)
    rewrite_seed_bytes_equality(destination)
    # The seed resolves stage1 and rt relative to the selected std root.
    link_source((destination / "compiler").resolve(), destination / "stage1")
    link_source((destination / "runtime").resolve(), destination / "rt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("mem_source", choices=("mem.kova",))
    parser.add_argument("--seed-0-5-0", action="store_true",
                        help="stage Tier 0 for the 0.5.0 bitcode seed")
    parser.add_argument("--portable-seed", action="store_true",
                        help="apply compatibility transformations for the portable seed")
    parser.add_argument("--seed-key-adapters", action="store_true",
                        help="apply the KOV-2058 key-adapter transforms to the staged sources")
    parser.add_argument("--stage-direct-l1", action="store_true",
                        help="stage unmodified sources plus the closed 7-file kova_isa L1 allowlist for direct KOVA_BOOTSTRAP")
    args = parser.parse_args()
    if args.portable_seed and (args.seed_0_5_0 or args.seed_key_adapters or args.stage_direct_l1):
        parser.error("--portable-seed cannot be combined with 0.5.0 seed or direct-l1 modes")
    mem = Path("mem") / args.mem_source
    if args.destination.exists():
        shutil.rmtree(args.destination)
    if args.stage_direct_l1:
        for name in ("std", "compiler", "runtime"):
            shutil.copytree(args.source / name, args.destination / name)
        if (args.source / "x").is_dir():
            shutil.copytree(args.source / "x", args.destination / "x")
        if (args.source / "contracts" / "std_core_manifest.json").is_file():
            (args.destination / "contracts").mkdir(parents=True, exist_ok=True)
            shutil.copy2(args.source / "contracts" / "std_core_manifest.json",
                         args.destination / "contracts" / "std_core_manifest.json")
        if (args.source / "CMakeLists.txt").is_file():
            shutil.copy2(args.source / "CMakeLists.txt", args.destination / "CMakeLists.txt")
        stage_kova_isa_l1(args.source, args.destination)
        return
    if args.seed_key_adapters:
        shutil.copytree(args.source / "std", args.destination / "std")
        stage_seed_distribution(args.source, args.destination)
        return
    tier0 = args.source / "cmake/std_bootstrap_tier0.txt"
    for entry in tier0.read_text(encoding="utf-8").splitlines():
        source = args.source / entry
        files = source.rglob("*") if source.is_dir() else (source,)
        for path in files:
            if path.suffix not in (".kova", ".bmeta", ".comptime"):
                continue
            destination = args.destination / path.relative_to(args.source)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if args.seed_0_5_0 or args.seed_key_adapters:
                shutil.copy2(path, destination)
            elif args.portable_seed:
                stage_std_source(path, destination)
            elif path.suffix == ".kova":
                destination.write_text(
                    rewrite_stage0_cfg_predicates(
                        strip_stage0_policy_annotations(strip_stage0_lang_annotations(path.read_text(encoding="utf-8")))
                    ),
                    encoding="utf-8",
                )
            else:
                shutil.copy2(path, destination)
    if args.seed_0_5_0:
        stage_seed_distribution(args.source, args.destination)
        rewrite_seed_0_5_0_equality(args.destination)
        return
    if args.portable_seed:
        # The compiler still relies on shared, handle-backed Vec/Bytes and map
        # values. The seed cannot instantiate their affine replacements. Pin only
        # the affected Tier-0 sources, including pre-scoped locks and task wrappers.
        # Rebuild with git archive --format=zip using the archive comment (commit)
        # and its .kova member names. No Git history is required at build time.
        with zipfile.ZipFile(args.source / "cmake/stage0_std.zip") as archive:
            for entry in archive.namelist():
                if not entry.endswith(".kova"):
                    continue
                path = Path(archive.extract(entry, args.destination))
                stage_std_source(path, path)
        compatible = re.sub(
            r"^impl MemManager for (?:BudgetArenaMgr|GenPool64Mgr) \{\n.*?^\}\n",
            "",
            (args.destination / "std" / mem).read_text(encoding="utf-8"),
            flags=re.MULTILINE | re.DOTALL,
        )
        # Backport the public budget constructors to the pinned integer SDK.
        # Keep the same bodies for every Stage-0 consumer, including user
        # fixtures. No rewriting of call sites or of allocation failures.
        current_mem = (args.source / "std" / mem).read_text(encoding="utf-8")
        start = current_mem.index("    pub fn unbounded_budget()")
        end = current_mem.index("\n    }", current_mem.index("    pub fn try_unbounded()", start)) + 6
        constructors = current_mem[start:end].replace("-> ByteSize", "-> i64")
        constructors = re.sub(r"ByteSize\.b\(([0-9_]+)\)", r"\1", constructors)
        compatible += "\nimpl ArenaMgr {\n" + constructors + "\n}\n"
        # The pinned memory module still carries the retired manager and its FFI.
        compatible = re.sub(
            r'^extern "C" fn keel_local_gc_create\(.*?^impl LocalGcMgr \{\n.*?^\}\n\n',
            "", compatible, flags=re.MULTILINE | re.DOTALL,
        )
        # The endian value types use layout witness derives introduced after the seed.
        compatible = compatible.replace("import endian\n", "")
        compatible = compatible.replace("import core.atomic.", "import rt.atomic.")
        (args.destination / "std" / mem).write_text(compatible, encoding="utf-8")

    for path in (args.destination / "std").rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        if "import core.atomic." in source:
            path.write_text(source.replace("import core.atomic.", "import rt.atomic."), encoding="utf-8")
    for path in (args.destination / "std").rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        path.write_text(rewrite_stage0_cfg_predicates(source), encoding="utf-8")

    # The compiler canonicalizes source paths to verify that bundled modules
    # belong to the selected distribution. Keep their sources inside it.
    staged_rt = args.destination / "runtime"
    shutil.copytree(args.source / "runtime", staged_rt)
    for path in staged_rt.rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        path.write_text(rewrite_stage0_cfg_predicates(source), encoding="utf-8")
    atomic_source = (args.source / "bootstrap" / "stage0_atomic.kova" if args.portable_seed
                     else args.source / "runtime" / "atomic.kova")
    atomic = atomic_source.read_text(encoding="utf-8")
    (staged_rt / "atomic.kova").write_text(
        atomic.replace("package core.atomic", "package rt.atomic"), encoding="utf-8",
    )
    if args.portable_seed:
        for path in staged_rt.rglob("*.kova"):
            source = path.read_text(encoding="utf-8")
            compatible = lower_repr_align(source)
            if compatible != source:
                path.write_text(compatible, encoding="utf-8")
    link_source(staged_rt, args.destination / "rt")
    stage_kova_isa_l1(args.source, args.destination)
    compiler = args.destination / "compiler"
    shutil.copytree(args.source / "compiler", compiler)
    for path in compiler.rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        path.write_text(strip_stage0_policy_annotations(source), encoding="utf-8")
    if args.portable_seed:
        storage = compiler / "storage" / "bytes.kova"
        seal = args.destination / "std" / "collections" / "compiler_seal.kova"
        seal.write_text(seed_storage_seal(storage.read_text(encoding="utf-8")), encoding="utf-8")
        for path in compiler.rglob("*.kova"):
            source = path.read_text(encoding="utf-8")
            compatible = seed_compiler_source(path.name, source)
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
        if digest.exists():
            source = digest.read_text(encoding="utf-8")
            digest.write_text(source.replace(
                "    let scratch = ArenaMgr.unbounded()\n"
                "    defer scratch.destroy()\n"
                "    return with (mem: scratch) {\n"
                "        scratch.evacuate(bmeta_merge_root_digest(input_scope, root, root_digest, deps))\n"
                "    }",
                "    return bmeta_merge_root_digest(input_scope, root, root_digest, deps)",
            ), encoding="utf-8")
        # As with the digest above, Stage-0 misattributes the evacuated result.
        # Parse into the declaration arena when building with the portable seed.
        contracts = compiler / "hir_contracts.kova"
        if contracts.exists():
            source = contracts.read_text(encoding="utf-8")
            original = (
                "    let checked = with (mem: fn_hir_arena) {\n"
                "        let value = hir_contract_parse(input_scope, decl_scope, frame_scope, eval_scope, emit_scope, report_scope, request_scope, hir_contract_capture(), first, end, name)\n"
                "        fn_hir_arena.evacuate(value)\n"
                "    }"
            )
            if source.count(original) != 1:
                raise ValueError("expected one hir contract arena expression")
            contracts.write_text(source.replace(
                original,
                "    let checked = hir_contract_parse(input_scope, decl_scope, frame_scope, eval_scope, emit_scope, report_scope, request_scope, hir_contract_capture(), first, end, name)",
            ), encoding="utf-8")
    for path in compiler.rglob("*.kova"):
        source = path.read_text(encoding="utf-8")
        path.write_text(rewrite_stage0_cfg_predicates(source), encoding="utf-8")
    link_source(compiler, args.destination / "stage1")


if __name__ == "__main__":
    main()
