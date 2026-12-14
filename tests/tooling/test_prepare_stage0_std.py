"""Stage-0 source layout and fallback for hosts without symlink permission."""

from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "cmake" / "prepare_stage0_std.py"


class PrepareStage0StdTests(unittest.TestCase):
    def test_prebuilt_bootstrap_atomic_layout(self):
        root = SCRIPT.parents[1]
        staged = Path(self.enterContext(tempfile.TemporaryDirectory())) / "stage0-sources-native"
        subprocess.run([sys.executable, SCRIPT, root, staged, "mem.kova", "--portable-seed"], check=True)
        atomic = (root / "bootstrap/stage0_atomic.kova").read_bytes()
        for name in ("core/atomic.kova", "std/core/atomic.kova"):
            self.assertEqual((staged / name).read_bytes(), atomic)
        self.assertIn("import rt.atomic.", (staged / "std/mem/mem.kova").read_text())

    def test_stages_legacy_atomic_source_layout(self):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = SCRIPT.parents[1]
        staged = tmp_path / "stage0-sources"
        subprocess.run([sys.executable, SCRIPT, root, staged, "mem.kova", "--portable-seed"], check=True)

        assert (staged / "std/compress/lz4.kova").is_file()
        assert not (staged / "std/compress/zstd.kova").exists()
        assert not (staged / "std/http").exists()
        mem = (staged / "std/mem/mem.kova").read_text(encoding="utf-8")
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
        assert "scratch.evacuate(bmeta_shared_body_digest_impl" not in (staged / "compiler/bmeta_emit.kova").read_text()
        core_atomic = (staged / "core/atomic.kova").read_text(encoding="utf-8")
        assert "package core.atomic" in core_atomic
        for layout in ("runtime", "rt"):
            atomic = (staged / layout / "atomic.kova").read_text(encoding="utf-8")
            assert atomic == core_atomic.replace("package core.atomic", "package rt.atomic")
        for layout in ("stage1", "compiler"):
            assert (staged / layout / "kova_s1.kova").is_file()
            contracts = (staged / layout / "hir_contracts.kova").read_text(encoding="utf-8")
            assert "let checked = hir_contract_parse(parsing, hir_contract_capture(), first, end, name)" in contracts
            assert "fn_hir_arena.evacuate(value)" not in contracts
        original = (root / "compiler/hir_contracts.kova").read_text(encoding="utf-8")
        assert "fn_hir_arena.evacuate(value)" in original


    def check_link_source_copy_fallback(self, is_directory):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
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

        with patch.object(Path, "symlink_to", symlink_denied):
            link_source(source, destination)

        assert not destination.is_symlink()
        copied = destination / "arch.kova" if is_directory else destination
        assert copied.read_bytes() == contents


    def test_link_source_file_copy_fallback(self):
        self.check_link_source_copy_fallback(False)


    def test_link_source_directory_copy_fallback(self):
        self.check_link_source_copy_fallback(True)
