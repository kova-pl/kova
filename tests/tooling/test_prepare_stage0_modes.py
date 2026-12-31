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
    def assert_seed_0_5_0_staging(self, staged, *, operator_equality):
        workspace = Path("std/sys/workspace/workspace.kova")
        source = (staged / workspace).read_text(encoding="utf-8")
        # The 0.5.2 manifest already supplies the default. Staging must
        # preserve the constructor, including the single lint initializer.
        self.assertEqual(source.count("lint: None"), 1)
        self.assertEqual(source, (ROOT / workspace).read_text(encoding="utf-8"))
        for name in ("compiler/kova_s1.kova", "runtime/atomic.kova"):
            self.assertEqual((staged / name).read_bytes(), (ROOT / name).read_bytes())
        for name, original, adapted in (
            ("std/bytes/bytes.kova", b"fn eq(self, other: []u8)", b"fn eq_slice(self, other: []u8)"),
            ("std/fs/mem/mem.kova", b".name.eq(name.as_bytes())", b".name.eq_slice(name.as_bytes())"),
            ("std/compress/lz4.kova", b"out.eq(expected)", b"out.eq_slice(expected)"),
        ):
            expected = (ROOT / name).read_bytes().replace(original, adapted)
            self.assertEqual((staged / name).read_bytes(), expected, name)
        self.assertTrue((staged / "rt/atomic.kova").is_file())
        self.assertTrue((staged / "stage1/kova_s1.kova").is_file())
        self.assertTrue(any((staged / "std/bits").glob("*.kova")))
        for name in ("std/hash/blake3.kova", "std/hash/crc.kova",
                     "std/hash/hash.kova", "std/hash/xxh3.kova"):
            self.assertEqual((staged / name).read_bytes(), (ROOT / name).read_bytes())
        self.assertIn("pub fn hash_with", (staged / "std/hash/hash.kova").read_text(encoding="utf-8"))
        locks = Path("std/sync/locks.kova")
        original = (ROOT / locks).read_text(encoding="utf-8")
        self.assertIn("    init: send fn() -> T,", original)
        self.assertEqual((staged / locks).read_text(encoding="utf-8"),
                         original.replace("    init: send fn() -> T,", "    init: fn() -> T,"))
        tasks = Path("std/task/task.kova")
        original = (ROOT / tasks).read_text(encoding="utf-8")
        self.assertIn("scoped send once fn() -> void", original)
        task_source = (staged / tasks).read_text(encoding="utf-8")
        self.assertNotRegex(task_source, r": (?:scoped |send )")
        self.assertIn("let job_A: once fn() -> void", task_source)
        self.assertIn("let start: fn(i64) -> void", task_source)
        self.assertIn("body: @no_suspend fn() -> T", task_source)
        self.assertIn("@scoped(body)", task_source)
        self.assertEqual(task_source.count("let _ = move body; return Err(SpawnErr."), 6)
        admission = (staged / "std/task/admission.kova").read_text(encoding="utf-8")
        self.assertNotIn("if pressure > 0\n        &&", admission)
        keys = (staged / "std/collections/key.kova").read_text(encoding="utf-8")
        map_source = (staged / "std/collections/map.kova").read_text(encoding="utf-8")
        self.assertIn("impl[T: StableHashKey] PartialEq for StableKey[T]", keys)
        self.assertIn("impl[T: StableOrdKey] PartialEq for OrderedStableKey[T]", keys)
        for adapter in ("StableKey[T]", "OrderedStableKey[T]", "PairKey[A, B]"):
            for trait in ("Eq", "PartialOrd", "Ord"):
                self.assertNotIn(f" {trait} for {adapter}", keys)
        self.assertNotIn("@no_suspend scoped fn(i64, i64, i64)", map_source)
        for name, guard, call, comparison in (
            ("compiler/storage/map.kova", "entry.hash == hash && ",
             "key.eq(entry.key)", "key == entry.key"),
            ("std/collections/map.kova", "unsafe { (*slot_ptr).hash } == hash && unsafe { ",
             "(*slot_ptr).key.eq(key)", "(*slot_ptr).key == key"),
        ):
            source = (staged / name).read_text(encoding="utf-8")
            self.assertIn(guard + (comparison if operator_equality else call), source)
            self.assertNotIn(call if operator_equality else comparison, source)
        for name in ("std/collections/map.kova", "std/collections/index_map.kova",
                     "compiler/storage/map.kova", "compiler/llvm_ir_analysis_types.kova"):
            source = (staged / name).read_text(encoding="utf-8")
            self.assertIn("import std.cmp.{Eq, PartialEq}", source)
            self.assertIn("PartialEq + Eq + Hash", source)
            self.assertNotIn("impl[K: Eq + Hash", source)
            self.assertNotIn("impl[T: Eq + Hash", source)

    def test_seed_0_5_0_explicit_manifest_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "stage0-sources-0.5.0"
            subprocess.run([sys.executable, str(SCRIPT), str(ROOT), str(staged),
                            "mem.kova", "--seed-0-5-0"], check=True)
            self.assert_seed_0_5_0_staging(staged, operator_equality=True)

    def test_seed_key_adapters(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "stage0-key-adapters"
            subprocess.run([sys.executable, str(SCRIPT), str(ROOT), str(staged),
                            "mem.kova", "--seed-key-adapters"], check=True)
            self.assert_seed_0_5_0_staging(staged, operator_equality=False)

    def test_staging_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            native, seed = (Path(tmp) / name for name in ("native", "seed"))
            for dest, flags in ((native, []), (seed, ["--portable-seed"])):
                subprocess.run([sys.executable, str(SCRIPT), str(ROOT), str(dest),
                                "mem.kova", *flags], check=True)

            prepare = runpy.run_path(str(SCRIPT))

            # Native Tier 0 drops annotations the pinned Stage-0 compiler
            # predates; Stage-1 reads the untouched source tree directly.
            for path in (native / "std").rglob("*"):
                if path.is_file():
                    source_path = ROOT / path.relative_to(native)
                    if path.suffix != ".kova":
                        self.assertEqual(path.read_bytes(), source_path.read_bytes(), str(path))
                        continue
                    source = source_path.read_text(encoding="utf-8")
                    expected = prepare["rewrite_stage0_cfg_predicates"](
                        prepare["strip_stage0_policy_annotations"](
                            prepare["strip_stage0_lang_annotations"](source)))
                    self.assertEqual(path.read_text(encoding="utf-8"), expected, str(path))
            for name in ("std/bytes/bytes.kova", "std/collections/vec.kova"):
                self.assertIn("Drop for", (native / name).read_text(encoding="utf-8"))
                self.assertNotIn("Drop for", (seed / name).read_text(encoding="utf-8"))
            with zipfile.ZipFile(ROOT / "cmake/stage0_std.zip") as archive:
                legacy_vec = archive.read("std/collections/vec.kova").decode()
            self.assertNotEqual(legacy_vec, (native / "std/collections/vec.kova").read_text(encoding="utf-8"))
            lowered_vec = prepare["seed_std_source"](legacy_vec)
            self.assertEqual(lowered_vec, (seed / "std/collections/vec.kova").read_text(encoding="utf-8"))

            for directory in ("compiler", "runtime"):
                for path in (native / directory).rglob("*"):
                    if path.is_file():
                        source_path = ROOT / path.relative_to(native)
                        if path.suffix != ".kova":
                            self.assertEqual(path.read_bytes(), source_path.read_bytes(), str(path))
                            continue
                        source = source_path.read_text(encoding="utf-8")
                        expected = prepare["rewrite_stage0_cfg_predicates"](
                            prepare["strip_stage0_policy_annotations"](source))
                        self.assertEqual(path.read_text(encoding="utf-8"), expected, str(path))
            for name in ("build_fetch", "driver_doc_runner", "host_project_native_ownership"):
                path = Path("compiler") / (name + ".kova")
                self.assertIn(".timeout(Duration.from_ms(", (native / path).read_text(encoding="utf-8"))
                self.assertIn(".timeout_ms(", (seed / path).read_text(encoding="utf-8"))
                self.assertNotIn("import std.time.{Duration}", (seed / path).read_text(encoding="utf-8"))
            self.assertIn("defer lines.destroy()", (seed / "compiler/driver_doc_render.kova").read_text(encoding="utf-8"))
            self.assertIn("defer lines.drop()", (native / "compiler/driver_doc_render.kova").read_text(encoding="utf-8"))
            self.assertIn("let candidate_buf = Bytes.create() catch { continue }",
                          (seed / "compiler/lint/autofix.kova").read_text(encoding="utf-8"))
            obs_server = (seed / "compiler/obs_server.kova").read_text(encoding="utf-8")
            self.assertIn("payload: Bytes.create() catch { return None }", obs_server)
            self.assertNotIn("Bytes.new()", obs_server)
            client = (seed / "compiler/obs_client.kova").read_text(encoding="utf-8")
            self.assertIn("fn obs_read_le(bytes: Bytes", client)
            self.assertIn("for obs_index_shard in 0..e.shards.len()", client)
            self.assertIn("let shard = e.shards.index_get(obs_index_shard)", client)
            self.assertIn("for i in 0..shards {", client)
            self.assertIn("args.slice_owned(0, 80)", client)
            self.assertNotIn(".as_slice()", client)
            cli = (seed / "compiler/host_obs_cli.kova").read_text(encoding="utf-8")
            self.assertIn("obs_json_redact(text, false, paths[0..0])", cli)
            self.assertIn("import std.sys.workspace.{manifest_cpu}",
                          (seed / "compiler/compile_session.kova").read_text(encoding="utf-8"))
            self.assertIn("Bytes.owned_with_capacity(0) catch { unreachable() }",
                          (seed / "compiler/kova_query_build.kova").read_text(encoding="utf-8"))
            self.assertIn("Bytes.owned_with_capacity(0) catch { unreachable() }",
                          (seed / "compiler/doc_tags.kova").read_text(encoding="utf-8"))
            self.assertIn("let mut wire = move input", cli)
            self.assertIn("(client.exchange)(move request)", client)
            self.assertIn("exchange(move wire)", cli)
            self.assertIn("wire.slice_owned(OBS_WIRE_HEADER_SIZE, wire.len())", cli)
            self.assertNotIn(".as_ptr()", cli)
            for module, sig in (
                ("host_obs_cli", "exchange: fn"),
                ("obs_client", "exchange: mut fn"),
            ):
                file = Path("compiler") / (module + ".kova")
                self.assertIn(f"{sig}([]u8) -> Option[Bytes]", (native / file).read_text(encoding="utf-8"))
                self.assertIn(f"{sig}(Bytes) -> Option[Bytes]", (seed / file).read_text(encoding="utf-8"))
            mtls = (seed / "compiler/obs_mtls.kova").read_text(encoding="utf-8")
            self.assertIn("wire.reserve(length)", mtls)
            self.assertNotIn(".as_slice()", mtls)
            host = Path("compiler/opt/persistent_test_host.kova")
            self.assertIn("let limit = ByteSize.b(", (native / host).read_text(encoding="utf-8"))
            self.assertIn("let limit = TEST_HOST_MAX_FRAME", (seed / host).read_text(encoding="utf-8"))
            wait_core = Path("runtime/sync/wait_core.kova")
            self.assertIn("@repr(.c, align: 64)", (native / wait_core).read_text(encoding="utf-8"))
            self.assertIn("@repr(.c)\n@align(64)", (seed / wait_core).read_text(encoding="utf-8"))
            self.assertNotIn("@repr(.c, align: 64)", (seed / wait_core).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
