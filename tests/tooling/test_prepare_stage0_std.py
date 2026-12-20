"""Stage-0 source layout and fallback for hosts without symlink permission."""

from pathlib import Path
import runpy
import subprocess
import sys

try:
    import pytest
except ModuleNotFoundError:
    class _PytestMark:
        @staticmethod
        def parametrize(*args, **kwargs):
            return lambda function: function

    class _PytestCompat:
        mark = _PytestMark()

    pytest = _PytestCompat()


SCRIPT = Path(__file__).resolve().parents[2] / "cmake" / "prepare_stage0_std.py"


def test_seed_skips_only_new_lint_policies():
    lower = runpy.run_path(str(SCRIPT))["seed_compiler_source"]
    retained = '@allow(W0101, reason: "existing")\nfn example() {}\n'
    source = '@allow(W1001, reason: "optional")\n    @allow(W1210, reason: "bounded lifetime")\n' + retained
    assert lower("example.kova", source) == retained


def test_stage0_strips_indented_multiline_metadata_annotations():
    strip = runpy.run_path(str(SCRIPT))["strip_stage0_unsupported_annotations"]
    source = '''impl Example {
    @doc("nested (parentheses)",
         "continued")
    @callback_sync
    @callback_send
    @experimental(reason: "future")
    @inline
    fn run(self) {}
}
'''
    assert strip(source) == '''impl Example {
    @inline
    fn run(self) {}
}
'''


def test_stages_legacy_atomic_source_layout(tmp_path):
    root = SCRIPT.parents[1]
    staged = tmp_path / "stage0-sources"
    subprocess.run([sys.executable, SCRIPT, root, staged, "mem.kova", "--portable-seed"], check=True)

    assert (staged / "std/compress/lz4.kova").is_file()
    assert not (staged / "std/compress/zstd.kova").exists()
    assert not (staged / "std/http").exists()
    mem = (staged / "std/mem/mem.kova").read_text(encoding="utf-8")
    assert "pub fn unbounded_budget() -> i64" in mem
    assert "pub fn unbounded() -> ArenaMgr" in mem
    assert "pub fn try_unbounded() -> Option[ArenaMgr]" in mem
    assert "return ArenaMgr.try_create(ArenaMgr.unbounded_budget())" in mem
    assert "import rt.atomic." in mem
    assert "@experimental" not in mem
    assert "@experimental" not in (staged / "std/crypto/crypto.kova").read_text()
    assert "import core.atomic." not in mem
    assert "impl[Root] MutIsland[Root] {" in mem
    assert "Drop for" not in mem
    owners = (staged / "std/fs/fs.kova").read_text()
    assert "impl Drop for File" not in owners
    assert "pub fn destroy(move self)" in owners.rsplit("impl File {", 1)[1].split("\n}", 1)[0]
    generic = (staged / "std/collections/inline_vec/array_vec.kova").read_text()
    assert "Drop for ArrayVec" not in generic
    assert "pub fn destroy(move self)" in generic.rsplit("impl[T, const N: usize] ArrayVec[T, N] {", 1)[1]
    assert "fn(mut T)" not in (staged / "std/sync/locks.kova").read_text()
    assert "Bytes.owned_with_capacity(" in (staged / "compiler/kova_s1_codegen.kova").read_text()
    assert "defer lines.destroy()" in (staged / "compiler/driver_doc_render.kova").read_text()
    assert "__format_buffer.drop()" in (staged / "compiler/hir_derive.kova").read_text()
    digest = (staged / "compiler/bmeta_emit.kova").read_text()
    assert "scratch.evacuate(bmeta_merge_root_digest" not in digest
    assert "return bmeta_merge_root_digest(input_scope, root, root_digest, deps)" in digest
    assert "scratch.evacuate(bmeta_merge_root_digest" in (root / "compiler/bmeta_emit.kova").read_text()
    core_atomic = (staged / "core/atomic.kova").read_text(encoding="utf-8")
    assert "package core.atomic" in core_atomic
    for layout in ("runtime", "rt"):
        atomic = (staged / layout / "atomic.kova").read_text(encoding="utf-8")
        assert atomic == core_atomic.replace("package core.atomic", "package rt.atomic")
    for layout in ("stage1", "compiler"):
        assert (staged / layout / "kova_s1.kova").is_file()
        contracts = (staged / layout / "hir_contracts.kova").read_text(encoding="utf-8")
        assert "let checked = hir_contract_parse(input_scope, decl_scope, frame_scope, eval_scope, emit_scope, report_scope, request_scope, hir_contract_capture(), first, end, name)" in contracts
        assert "fn_hir_arena.evacuate(value)" not in contracts
    original = (root / "compiler/hir_contracts.kova").read_text(encoding="utf-8")
    assert "fn_hir_arena.evacuate(value)" in original


@pytest.mark.parametrize("is_directory", [False, True], ids=["file", "directory"])
def test_link_source_copy_fallback(tmp_path, monkeypatch, is_directory):
    link_source = runpy.run_path(str(SCRIPT))["link_source"]
    source = tmp_path / ("runtime" if is_directory else "arch.kova")
    destination = tmp_path / "staged"
    contents = b"package rt.arch\n"
    if is_directory:
        source.mkdir()
        (source / "arch.kova").write_bytes(contents)
    else:
        source.write_bytes(contents)

    def symlink_denied(self, target, target_is_directory=False):
        assert target_is_directory == is_directory
        raise OSError("symlink creation is unavailable")

    monkeypatch.setattr(Path, "symlink_to", symlink_denied)
    link_source(source, destination)

    assert not destination.is_symlink()
    copied = destination / "arch.kova" if is_directory else destination
    assert copied.read_bytes() == contents


def test_seed_domain_storage_preserves_runtime_type_names():
    lower = runpy.run_path(str(SCRIPT))["seed_compiler_source"]
    source = """import stage1.storage.vec.{DomainVec}
import stage1.storage.map.{DomainMap, DomainSet}
let rows = DomainVec[DomainMap[String, DomainSet[i64]]].new()
let name = "DomainVec" // DomainMap
"""
    assert lower("rows.kova", source) == """import std.collections.{Vec}
import std.collections.{HashMap, HashSet}
let rows = Vec[HashMap[String, HashSet[i64]]].new()
let name = "DomainVec" // DomainMap
"""


def test_seed_uses_checked_handle_copy_for_pir_hashes():
    lower = runpy.run_path(str(SCRIPT))["seed_compiler_source"]
    source = SCRIPT.parents[1] / "compiler/pir/pir_model.kova"
    adapted = lower(source.name, source.read_text())
    assert "out.append_range(" not in adapted
    assert "end > self.bytes.len()" in adapted
    assert "try out.reserve(end - start)" in adapted
    assert "try out.push_byte(byte)" in adapted


def test_seed_uses_bounded_lz4_handle_calls():
    lower = runpy.run_path(str(SCRIPT))["seed_compiler_source"]
    source = SCRIPT.parents[1] / "compiler/opt/kbir_flat_snapshot.kova"
    adapted = lower(source.name, source.read_text())
    assert "buffer_slice" not in adapted
    assert "lz4_block_compress_into(out, input, 0, input.len())" in adapted
    assert "lz4_block_decompress_into(out, data, STATE_SCHEMA_HEADER_BYTES, data.len()" in adapted
    assert "limits.max_output_bytes = decoded" in adapted
    assert "if out.len() != decoded" in adapted


def test_no_drop_downgrade_is_limited_to_portable_sdk_declarations(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    stage = module["stage_std_source"]
    root = SCRIPT.parents[1]
    contracts = module["SEED_NODROP_TRAITS"]
    assert sum(map(len, contracts.values())) == 7
    modern = tmp_path / "native"
    subprocess.run([sys.executable, SCRIPT, root, modern, "mem.kova"], check=True)
    for path, names in contracts.items():
        source = root / path
        original = source.read_text()
        assert "NoDrop" not in (modern / path).read_text()
        assert "@experimental" not in (modern / path).read_text()
        dest = tmp_path / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        stage(source, dest)
        for name in names:
            assert f"trait {name}: NoDrop {{" in original
            assert f"trait {name} {{" in dest.read_text()
        assert source.read_text() == original
    other = tmp_path / "other.kova"
    other.write_text("pub trait MemManager: NoDrop {\n}\n")
    stage(other, tmp_path / "unchanged.kova")
    assert (tmp_path / "unchanged.kova").read_text() == other.read_text()
    sdk = tmp_path / "std/mem/mem.kova"
    extra = "// trait MemManager: NoDrop {\ntrait Other: NoDrop {\n}\n"
    sdk.write_text(extra + "pub trait MemManager: NoDrop {\n}\n")
    stage(sdk, tmp_path / "mixed.kova")
    assert (tmp_path / "mixed.kova").read_text() == extra + "pub trait MemManager {\n}\n"


def test_portable_seed_reuses_storage_seals_without_exposing_buffer_addresses():
    helpers = runpy.run_path(str(SCRIPT))
    compiler = SCRIPT.parents[1] / "compiler"
    seal = helpers["seed_storage_seal"]((compiler / "storage/bytes.kova").read_text())
    assert "package std.collections" in seal
    assert "keel_typed_buf_data(rows.handle)" in seal
    assert "contiguous_stride[T]()" in seal
    assert "target_family:" not in seal
    assert "Domain" not in seal
    for path in (compiler / "host_cache_accel.kova", compiler / "pir/pir_model.kova"):
        adapted = helpers["seed_compiler_source"](path.name, path.read_text())
        assert "import stage1.storage.bytes" not in adapted
        assert "import std.collections.compiler_seal.{" in adapted
        assert "import std.bytes.{Bytes}" in adapted
