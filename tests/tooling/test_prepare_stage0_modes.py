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
            for dest, flags in ((native, []), (seed, ["--portable-seed"])):
                subprocess.run([sys.executable, str(SCRIPT), str(ROOT), str(dest),
                                "mem.kova", *flags], check=True)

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
            host = Path("compiler/opt/persistent_test_host.kova")
            self.assertIn("let limit = ByteSize.b(", (native / host).read_text())
            self.assertIn("let limit = TEST_HOST_MAX_FRAME", (seed / host).read_text())


if __name__ == "__main__":
    unittest.main()
