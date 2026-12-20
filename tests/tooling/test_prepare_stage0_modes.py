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

            helpers = runpy.run_path(str(SCRIPT))
            nodrop_traits = helpers["SEED_NODROP_TRAITS"]
            for path in (native / "std").rglob("*"):
                if path.is_file():
                    relative = str(path.relative_to(native))
                    expected = helpers["rewrite_stage0_cfg_predicates"](
                        helpers["strip_stage0_nodrop_supertraits"](
                            helpers["strip_visibility_annotations"](
                                (ROOT / relative).read_text(encoding="utf-8")
                            ),
                            nodrop_traits.get(relative, ()),
                        )
                    ).replace("import core.atomic.", "import rt.atomic.")
                    self.assertEqual(path.read_text(encoding="utf-8"), expected, str(path))
            for name in ("std/bytes/bytes.kova", "std/collections/vec.kova"):
                self.assertIn("Drop for", (native / name).read_text())
                self.assertNotIn("Drop for", (seed / name).read_text())
            task_source = (seed / "std/task/task.kova").read_text()
            self.assertNotIn("@callback_send", task_source)
            with zipfile.ZipFile(ROOT / "cmake/stage0_std.zip") as archive:
                legacy_vec = archive.read("std/collections/vec.kova").decode()
            self.assertNotEqual(legacy_vec, (native / "std/collections/vec.kova").read_text())
            lowered_vec = runpy.run_path(str(SCRIPT))["seed_std_source"](legacy_vec)
            self.assertEqual(lowered_vec, (seed / "std/collections/vec.kova").read_text())

            for directory in ("compiler", "core", "runtime"):
                for path in (native / directory).rglob("*"):
                    if path.is_file():
                        source = (ROOT / path.relative_to(native)).read_text(encoding="utf-8")
                        if directory == "compiler" and path.suffix == ".kova":
                            source = helpers["rewrite_stage0_cfg_predicates"](
                                helpers["strip_visibility_annotations"](source)
                            )
                        if directory == "runtime" and path.suffix == ".kova":
                            source = helpers["rewrite_stage0_cfg_predicates"](source)
                        if directory == "runtime" and path.name == "atomic.kova":
                            source = source.replace("package core.atomic", "package rt.atomic")
                        self.assertEqual(path.read_text(encoding="utf-8"), source, str(path))
            for name in ("build_fetch", "driver_doc_runner", "host_project_native_ownership"):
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
            self.assertIn("(client.exchange)(move request)", client)
            self.assertIn("exchange(move wire)", cli)
            self.assertIn("wire.slice_owned(OBS_WIRE_HEADER_SIZE, wire.len())", cli)
            self.assertNotIn(".as_ptr()", cli)
            for module in ("host_obs_cli", "obs_client"):
                file = Path("compiler") / (module + ".kova")
                self.assertIn("exchange: fn([]u8) -> Option[Bytes]", (native / file).read_text())
                self.assertIn("exchange: fn(Bytes) -> Option[Bytes]", (seed / file).read_text())
            mtls = (seed / "compiler/obs_mtls.kova").read_text()
            self.assertIn("wire.reserve(length)", mtls)
            self.assertNotIn(".as_slice()", mtls)
            host = Path("compiler/opt/persistent_test_host.kova")
            self.assertIn("let limit = ByteSize.b(", (native / host).read_text())
            self.assertIn("let limit = TEST_HOST_MAX_FRAME", (seed / host).read_text())


if __name__ == "__main__":
    unittest.main()
