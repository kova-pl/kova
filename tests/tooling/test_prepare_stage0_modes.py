"""Verify native and portable-seed bootstrap source isolation."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
import runpy


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "cmake/prepare_stage0_std.py"


class BootstrapSourceModesTest(unittest.TestCase):
    def test_staging_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            native, seed = (Path(tmp) / name for name in ("native", "seed"))
            tests = Path(tmp) / "stage1-tests"
            for dest, flags in ((native, []), (seed, ["--portable-seed"]), (tests, ["--stage1-tests"])):
                subprocess.run([sys.executable, str(SCRIPT), str(ROOT), str(dest),
                                "mem.kova", *flags], check=True)

            # Whitebox OsFs must use the same Writer contract and FsErr owner as the snapshot.
            with zipfile.ZipFile(ROOT / "cmake/stage0_std.zip") as archive:
                lower = runpy.run_path(str(SCRIPT))["seed_std_source"]
                for name in ("std/fs/fs.kova", "std/fs/capability/capability.kova"):
                    self.assertEqual((tests / name).read_text(), lower(archive.read(name).decode()))
                    self.assertEqual((seed / name).read_text(), lower((ROOT / name).read_text()))

            snapshot = "std/bytes/bytes.kova"
            self.assertIn("return Ok(snapshot.text)", (seed / snapshot).read_text())
            self.assertIn("words: [3]u64,", (tests / snapshot).read_text())
            self.assertIn("snapshot.words[0..3]", (tests / snapshot).read_text())
            self.assertEqual((tests / "std/collections/vec.kova").read_bytes(),
                             (seed / "std/collections/vec.kova").read_bytes())
            self.assertIn("let include_lines = attempt == 0",
                          (tests / "compiler/driver_diag_agent.kova").read_text())
            seed_atomic = (ROOT / "bootstrap/stage0_atomic.kova").read_text()
            self.assertEqual((seed / "core/atomic.kova").read_text(), seed_atomic)
            self.assertEqual((seed / "runtime/atomic.kova").read_text(),
                             seed_atomic.replace("package core.atomic", "package rt.atomic"))
            self.assertFalse((tests / "core/atomic.kova").exists())
            self.assertEqual((tests / "runtime/atomic.kova").read_bytes(),
                             (ROOT / "runtime/atomic.kova").read_bytes())
            self.assertIn("import rt.atomic.{atomic_cmpxchg_u64_raw, atomic_fetch_add_u64, "
                          "atomic_load_u64, atomic_store_u64}",
                          (tests / "std/mem/mem.kova").read_text())

            # Every staged native std file must match the current source.
            for path in (native / "std").rglob("*"):
                if path.is_file():
                    self.assertEqual(path.read_bytes(), (ROOT / path.relative_to(native)).read_bytes(), str(path))
            for name in ("std/bytes/bytes.kova", "std/collections/vec.kova"):
                self.assertIn("Drop for", (native / name).read_text())
                self.assertNotIn("Drop for", (seed / name).read_text())
            with zipfile.ZipFile(ROOT / "cmake/stage0_std.zip") as archive:
                legacy_vec = archive.read("std/collections/vec.kova").decode()
            self.assertNotEqual(legacy_vec, (native / "std/collections/vec.kova").read_text())
            lowered_vec = runpy.run_path(str(SCRIPT))["seed_std_source"](legacy_vec)
            self.assertEqual(lowered_vec, (seed / "std/collections/vec.kova").read_text())

            for directory in ("compiler", "core", "runtime"):
                for path in (native / directory).rglob("*"):
                    if path.is_file():
                        self.assertEqual(path.read_bytes(), (ROOT / path.relative_to(native)).read_bytes(), str(path))
            for name in ("build_fetch", "driver_doc_runner", "host_macho_hotpatch", "host_project_native_ownership"):
                path = Path("compiler") / (name + ".kova")
                self.assertIn(".timeout(Duration.from_ms(", (native / path).read_text())
                self.assertIn(".timeout_ms(", (seed / path).read_text())
                self.assertNotIn("import std.time.{Duration}", (seed / path).read_text())
            self.assertIn("defer lines.destroy()", (seed / "compiler/driver_doc_render.kova").read_text())
            self.assertIn("defer lines.drop()", (native / "compiler/driver_doc_render.kova").read_text())
            obs_server = (seed / "compiler/obs_server.kova").read_text()
            self.assertIn("payload: Bytes.create() catch { return None }", obs_server)
            self.assertNotIn("Bytes.new()", obs_server)
            client = (seed / "compiler/obs_client.kova").read_text()
            self.assertIn("fn obs_read_le(bytes: Bytes", client)
            self.assertIn("for obs_index_shard in 0..e.shards.len()", client)
            self.assertIn("let shard = e.shards.index_get(obs_index_shard)", client)
            self.assertIn("for i in 0..shards {", client)
            self.assertIn("args.slice_owned(0, 80)", client)
            self.assertNotIn(".as_slice()", client)
            cli = (seed / "compiler/host_obs_cli.kova").read_text()
            self.assertIn("obs_json_redact(text, false, paths[0..0])", cli)
            self.assertIn("let mut wire = move input", cli)
            mtls = (seed / "compiler/obs_mtls.kova").read_text()
            self.assertIn("wire.reserve(length)", mtls)
            self.assertNotIn(".as_slice()", mtls)
            host = Path("compiler/opt/persistent_test_host.kova")
            self.assertIn("let limit = ByteSize.b(", (native / host).read_text())
            self.assertIn("let limit = TEST_HOST_MAX_FRAME", (seed / host).read_text())


if __name__ == "__main__":
    unittest.main()
