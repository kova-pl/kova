"""Incremental native PIR acceptance. Every invocation is a fresh compiler process."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
VALUE = """package provider
fn private_value() -> i64 { return 41 }
pub fn value() -> i64 { return private_value() }
"""
READER = """package reader
import provider.{value}
pub fn read_value() -> i64 { return value() }
"""
ENTRY = """import reader.{read_value}
fn main() -> i64 { return read_value() }
"""


class IncrementalNative(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "cache"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        self.env.update(
            KEEL_NOOP_FASTPATH="0", KEEL_CGU_CACHE="1", KOVA_KPIR_TRACE="1",
            KEEL_GLOBAL_CACHE_DIR=str(self.cache), KEEL_CGU_JOBS="1",
            KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )

    def project(self, name, provider=VALUE, reader=READER, entry=ENTRY):
        path = self.root / name
        src = path / "src"
        src.mkdir(parents=True)
        (path / "mod.kova").write_text('Mod { name: "suite", paths: ["src"] }\n')
        for unit, text in (("provider", provider), ("reader", reader), ("main", entry)):
            (src / f"{unit}.kova").write_text(text)
        return path

    def native(self, path, result, misses=None, *args, keep_output=False, **options):
        output = path / ("app.exe" if os.name == "nt" else "app")
        if not keep_output:
            output.unlink(missing_ok=True)
        run = subprocess.run(
            [KOVA, "build", path, "--opt=0", "--timings", "--format=json", *args, "-o", output],
            cwd=self.root, text=True, capture_output=True, timeout=120, env=dict(self.env, **options),
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        timings = json.loads(run.stdout.splitlines()[-1])
        if not timings.get("noop_fastpath"):
            self.assertTrue(timings["kir_materialization_skipped"], timings)
        if misses is not None:
            self.assertEqual(timings["cgu_total"], 3, timings)
            self.assertEqual(timings["cgu_misses"], misses, timings)
            self.assertEqual(timings["cgu_hits"], 3 - misses, timings)
        binary = subprocess.run([output], cwd=path, text=True, capture_output=True, timeout=15)
        self.assertEqual(binary.returncode, result, binary.stdout + binary.stderr)
        return timings

    def rejected(self, path):
        binary = path / ("rejected.exe" if os.name == "nt" else "rejected")
        command = [KOVA, "build", path, "--opt=0", "--format=json", "-o", binary]

        def diagnostics(env):
            result = subprocess.run(command, cwd=self.root, text=True, capture_output=True,
                                    timeout=120, env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertFalse(binary.exists())
            errors = json.loads(result.stdout.splitlines()[0])["diagnostics"]
            self.assertTrue(errors, result.stdout)
            return errors

        warm = diagnostics(self.env)
        self.assertEqual(warm, diagnostics(dict(self.env, KEEL_NO_CACHE="1")))
        return warm

    def test_verified_noop_with_in_tree_cache_roots(self):
        path = self.project("nested")
        # Use arbitrary non-reserved names, as in the M12 perf harness.
        env = dict(KEEL_NOOP_FASTPATH="1", KEEL_LOCAL_CACHE_DIR=str(path / "local"),
                   KEEL_GLOBAL_CACHE_DIR=str(path / "global"), KOVA_KPIR_TRACE="0")
        self.native(path, 41, 3, **env)
        warm = self.native(path, 41, keep_output=True, **env)
        self.assertTrue(warm.get("noop_fastpath"), warm)
        (path / "src/provider.kova").write_text(VALUE.replace("41", "39"))
        self.native(path, 39, 1, **env)
        static_env = dict(env, KEEL_DEBUG_STATIC_RT="1")
        self.native(path, 39, **static_env)
        restored = self.native(path, 39, **static_env)
        self.assertTrue(restored.get("noop_fastpath"), restored)
        self.assertTrue(restored.get("noop_restored"), restored)

    def test_verified_noop_tracks_loaded_extension_sources(self):
        extensions = self.root / "x"
        extensions.mkdir()
        unused = extensions / "unused.kova"
        unused.write_text(VALUE)
        leaf = extensions / "leaf.kova"
        leaf.write_text("package leaf\npub fn leaf_value() -> i64 { return 42 }\n")
        path = self.project("distribution", provider=(
            "package provider\nimport x.leaf.{leaf_value}\npub fn value() -> i64 { return leaf_value() }\n"
        ))
        env = dict(KEEL_NOOP_FASTPATH="1", KOVA_KPIR_TRACE="0", KEEL_LOCAL_CACHE_DIR=str(path / "local"))
        self.native(path, 42, **env)
        unused.write_text(VALUE.replace("41", "40"))
        self.assertTrue(self.native(path, 42, keep_output=True, **env).get("noop_fastpath"))
        leaf.write_text(leaf.read_text().replace("42", "43"))
        self.assertFalse(self.native(path, 43, **env).get("noop_fastpath"))
        self.assertTrue(self.native(path, 43, keep_output=True, **env).get("noop_fastpath"))

    @unittest.skipIf(os.name == "nt", "requires an executable POSIX LLVM bridge wrapper")
    def test_worker_scope_drains_before_failure_and_retry(self):
        path = self.project("worker_retry")
        output = path / "app"
        worker = self.root / "worker"
        worker.write_text(f"""#!{sys.executable}
import os
import sys
import time
from pathlib import Path

args_raw = Path(sys.argv[-1]).read_bytes()
if args_raw.startswith(b"cbpir-emit-v1\\n"):
    lines = args_raw.decode("utf-8").splitlines()
    start_idx = int(lines[12])
    shard_count = int(lines[13])
    pos = 14
    for si in range(shard_count):
        shard = Path(lines[pos]).name
        fn_count = int(lines[pos + 12])
        pos += 13 + fn_count
        if si < start_idx:
            continue
        marker = Path(__file__).with_name(shard)
        marker.touch(exist_ok=False)
        if shard != os.environ.get("PASS_SHARD"):
            if shard == os.environ.get("DELAY_SHARD"):
                time.sleep(0.2)
            print("injected failure " + shard, file=sys.stderr)
            sys.exit(1)
os.execv({str(KOVA)!r}, [{str(KOVA)!r}, *sys.argv[1:]])
""")
        worker.chmod(0o755)

        def reject(jobs, **options):
            for marker in self.root.glob("module-*.o"):
                marker.unlink()
            env = dict(self.env, KEEL_CGU_JOBS=str(jobs), KOVA_LLVM_BRIDGE_WORKER_EXE=str(worker),
                       KEEL_BRIDGE_WORKER_NO_CACHE="1", **options)
            run = subprocess.run([KOVA, "build", path, "--opt=0", "-o", output], cwd=self.root,
                                 env=env, text=True, capture_output=True, timeout=120)
            log = run.stdout + run.stderr
            self.assertNotEqual(run.returncode, 0, log)
            self.assertIn("injected failure ", log)
            self.assertFalse(output.exists())
            self.assertFalse(list(self.cache.rglob("cgu-*.o")))
            return log.split("injected failure ", 1)[1].split()[0]

        first = reject(1)
        self.assertEqual([p.name for p in self.root.glob("module-*.o")], [first])
        # Force a later ticket to fail sooner. The diagnostic is still the
        # earliest ticket, and no successfully emitted sibling can be published.
        self.assertEqual(reject(3, DELAY_SHARD=first), first)
        second = reject(1, PASS_SHARD=first)
        self.assertNotEqual(first, second)
        self.assertEqual(reject(3, PASS_SHARD=first, DELAY_SHARD=second), second)
        self.native(path, 41, 3, KEEL_CGU_JOBS="4")
        self.native(path, 41, 0, KEEL_CGU_JOBS="1")

    def test_worker_counts_preserve_cold_native_output(self):
        from scripts.bench_m13_workload import generate, expected_output

        path = self.root / "generic"
        path.mkdir()
        generate(path, "C", "kova")
        output = path / ("app.exe" if os.name == "nt" else "app")
        baseline = None
        for jobs in ("1", "2", "4", "8"):
            with self.subTest(jobs=jobs):
                env = dict(self.env, KEEL_CGU_JOBS=jobs, KOVA_PIR_VERIFY_JOBS=jobs,
                           KEEL_GLOBAL_CACHE_DIR=str(self.root / jobs),
                           KEEL_LOCAL_CACHE_DIR=str(self.root / (jobs + "-local")))
                run = subprocess.run(
                    [KOVA, "build", ".", "--release", "--timings", "--format=json", "-o", output],
                    cwd=path, env=env, text=True, capture_output=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                timings = json.loads(run.stdout.splitlines()[-1])
                self.assertEqual(timings["cgu_hits"], 0)
                self.assertGreaterEqual(timings["cgu_misses"], 2)
                self.assertEqual(subprocess.check_output([output], cwd=path, timeout=15).strip(),
                                 str(expected_output("C")).encode())
                artifact = output.read_bytes()
                if baseline is None:
                    baseline = artifact
                self.assertTrue(artifact == baseline, f"different executable with {jobs} workers")
                output.unlink()

    def test_dynamic_workers_publish_only_completed_objects(self):
        path = self.project("workers")
        self.native(path, 41, 3, KEEL_CGU_JOBS="")
        self.native(path, 41, 0, KEEL_CGU_JOBS="auto")
        self.native(path, 41, 0, KEEL_CGU_JOBS="1")
        (path / "src/provider.kova").write_text(VALUE.replace("41", "40"))
        self.native(path, 40, 1, KEEL_CGU_JOBS="4")

    def test_parallel_borrow_check_reports_same_recursive_violation(self):
        from test_pir_scc_e0912_and_sema_json import BORROW_SOURCE

        source = self.root / "recursive.kova"
        source.write_text(BORROW_SOURCE)
        errors = []
        for jobs in ("1", "4"):
            run = subprocess.run(
                [KOVA, "check", source, "--format=json"], cwd=self.root,
                env=dict(self.env, KEEL_NO_CACHE="1", KOVA_PIR_VERIFY_JOBS=jobs),
                text=True, capture_output=True, timeout=120,
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("E0912", run.stdout + run.stderr)
            errors.append(run.stdout + run.stderr)
        self.assertEqual(*errors)

    def test_private_edit_can_resolve_language_import_against_cached_definition(self):
        body = READER.replace("return value()", "return value() + 0")
        path = self.project("patch", reader=body)
        env = dict(self.env, KEEL_FRONTEND_CACHE="1", KEEL_CGU_COUNT="4", KOVA_CGU_MODE="per-module")

        def build(expected):
            output = path / "app"
            output.unlink(missing_ok=True)
            run = subprocess.run([KOVA, "build", ".", "--opt=0", "--timings", "--format=json",
                                  "-o", output], cwd=path, env=env, capture_output=True,
                                 text=True, timeout=120, check=True)
            self.assertEqual(subprocess.run([output], cwd=path, env=env, timeout=15).returncode, expected)
            return json.loads(run.stdout.splitlines()[-1])

        build(41)
        (path / "src/reader.kova").write_text(body.replace("+ 0", "+ 1"))
        updated = build(42)
        self.assertEqual(updated["frontend_patch_hits"], 1, updated)
        self.assertEqual(updated["frontend_invalidations"], 0, updated)
        self.assertEqual(updated["cgu_misses"], 1, updated)

    def test_generated_cleanup_and_isolate_symbols_are_module_unique(self):
        # Different owners can emit the same local temporary ordinal. Their
        # entry points, captured layouts and release functions remain global.
        source = self.root / "captures.kova"
        source.write_text("""import std.err.{isolate}
fn first() {
    assert(isolate(|| -> void { assert_msg(false, "first") }).is_err())
}
fn second() {
    assert(isolate(|| -> void { assert_msg(false, "second") }).is_err())
}
fn main() {
    first()
    second()
}
""")
        kir = self.root / "captures.kir"
        output = self.root / ("captures.exe" if os.name == "nt" else "captures")
        result = subprocess.run(
            [KOVA, "build", source, "--opt=0", f"--emit-cbpir={kir}", "-o", output],
            cwd=self.root, env=self.env, timeout=120, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        names = [line.split()[1] for line in kir.read_text().splitlines()
                 if line.startswith(("FN $", "STRUCT $"))]
        for prefix in ("$isolate.entry.", "$isolate.env.", "$unwind.cleanup.", "$unwind.env."):
            generated = [name for name in names if name.startswith(prefix)]
            self.assertGreaterEqual(len(generated), 2, prefix)
            self.assertEqual(len(generated), len(set(generated)), prefix)
        binary = subprocess.run([output], cwd=self.root, timeout=15, text=True, capture_output=True)
        self.assertEqual(binary.returncode, 0, binary.stdout + binary.stderr)

    def test_error_manager_unwind_layout_across_definitions(self):
        # From test_stackless_coro.c fallback-err. This combination used to
        # give an i64 slot the captured TextBytes layout from another owner.
        source = self.root / "fallback.kova"
        source.write_text("""import std.task.{TaskMgr}
import std.time.{Deadline}
import std.err.{ErrorManager, ServiceErrMgr, isolate}
fn main() -> i64 {
    let mgr = TaskMgr.isolated(1, 4)
    defer mgr.destroy()
    mgr.spawn(move || {
        let err_mgr = ServiceErrMgr.create()
        defer err_mgr.destroy()
        let boundary: dyn ErrorManager = err_mgr
        with (err: boundary) {
            assert(isolate(|| -> void { assert_msg(false, "handled") }).is_err())
        }
        assert_eq(err_mgr.trap_count(), 1)
        assert_eq(err_mgr.last_trap() == "handled", true)
    }) catch { assert_eq(0, 1) }
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        result = subprocess.run(
            [KOVA, "run", "-O3", "--coro-mode=auto", source], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_spawn_does_not_renumber_other_functions(self):
        helper = """fn check_spawn(manager: TaskMgr) -> Result[void, SpawnErr] {
    let copy = 3
    return manager.spawn(move || { let _observed = copy })
}
"""
        provider = "package provider\nimport std.task.{TaskMgr, SpawnErr}\n" + helper + (
            "pub fn value() -> i64 { return 41 }\n"
        )
        reader = """package reader
import provider.{value}
import std.task.{TaskMgr}
import std.time.{Deadline}
@io
pub fn read_value() -> i64 {
    let manager = TaskMgr.local(8)
    defer manager.destroy()
    let n = value()
    assert(manager.spawn(move || { assert_eq(n, 41) }).is_ok())
    assert(manager.join(Deadline.none()))
    return n
}
"""
        path = self.project("tasks", provider, reader)
        cold = self.native(path, 41)
        self.assertGreater(cold["cgu_total"], 3)
        self.assertEqual(cold["cgu_misses"], cold["cgu_total"])
        self.assertEqual(self.native(path, 41)["cgu_misses"], 0)
        inserted = helper.replace("check_spawn", "first_spawn")
        (path / "src/provider.kova").write_text(provider.replace(helper, inserted + helper))
        update = self.native(path, 41)
        self.assertEqual(update["cgu_total"], cold["cgu_total"])
        self.assertEqual(update["cgu_misses"], 1)

    def test_generic_instance_stays_in_its_own_module(self):
        original = VALUE.replace("fn private_value", "fn identity[T](x: T) -> T { return x }\nfn private_value")
        original = original.replace("return 41", "return identity(41)")
        path = self.project("generics", original)
        self.native(path, 41, 3)
        self.native(path, 41, 0)
        source = path / "src/provider.kova"
        added = original.replace("return identity", "let _extra = identity(true)\n    return identity")
        source.write_text(added)
        self.native(path, 41, 1)
        source.write_text(added.replace("41", "42"))
        self.native(path, 42, 1)
        self.native(path, 42, KEEL_NO_CACHE="1")

    def test_changed_return_origin_and_shifted_diagnostics(self):
        from test_domain_sources import SWAP

        # Keep the generic recursive relay in another package. Changing only
        # its callee swaps which of the caller's arenas is still live.
        imports, definitions = SWAP.split("struct Pair", 1)
        definitions, entry = definitions.split("fn main", 1)
        provider = ("package provider\npub struct Pair" + definitions).replace(
            "first: T, second: T", "pub first: T, pub second: T"
        ).replace("fn relay", "pub fn relay")
        main = "import provider.{Pair, relay}\n" + imports + "fn main" + entry
        path = self.project("origins", provider, "package unused\n", main)
        self.native(path, 42)
        self.native(path, 42)
        (path / "src/provider.kova").write_text(provider.replace(
            "move p.second, second: move p.first", "move p.first, second: move p.second"
        ))
        failures = self.rejected(path)
        self.assertEqual({d["code"] for d in failures}, {"E0707"})
        self.assertTrue(any("let kept" in main.splitlines()[d["line"] - 1] for d in failures))
        (path / "src/main.kova").write_text("// move source positions\n\n" + main)
        shifted = self.rejected(path)
        self.assertEqual([d["line"] for d in shifted], [d["line"] + 2 for d in failures])

    def test_removed_impl_invalidates_unchanged_dyn_client(self):
        implementation = "impl Read for Item { fn read(self) -> i64 { return self.value } }\n"
        provider = """package provider
pub trait Read { fn read(self) -> i64; }
pub struct Item { pub value: i64 }
"""
        reader = """package reader
import provider.{Item, Read}
pub fn read_value() -> i64 {
    let view: dyn Read = Item { value: 41 }
    return view.read()
}
"""
        path = self.project("dyn", provider + implementation, reader)
        self.native(path, 41)
        self.native(path, 41)
        (path / "src/provider.kova").write_text(provider)
        errors = self.rejected(path)
        self.assertTrue(any("Read" in d["message"] and "Item" in d["message"] for d in errors), errors)

    def test_target_change_cannot_reuse_native_objects_for_wasm(self):
        path = self.project("targets")
        self.native(path, 41, 3)
        output = path / "program.wasm"

        def wasm(env):
            result = subprocess.run(
                [KOVA, "build", path, "--target=wasm32-unknown-unknown", "--opt=0",
                 "--format=json", "--timings", "-o", output],
                cwd=self.root, env=env, timeout=120, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout.splitlines()[-1])["cgu_hits"], 0)
            artifact = output.read_bytes()
            self.assertEqual(artifact[:4], b"\0asm")
            output.unlink()
            return artifact

        self.assertEqual(wasm(self.env), wasm(dict(self.env, KEEL_NO_CACHE="1")))
        self.native(path, 41, 0)

    def test_relocate_after_fresh_verification(self):
        self.native(self.project("a"), 41, 3)
        moved = self.project("b")
        self.native(moved, 41, 0)
        self.native(moved, 41, 0)
        # Equal relative names cannot hide a different private implementation.
        changed = self.project("c", VALUE.replace("41", "42"))
        self.native(changed, 42, 1)
        self.native(changed, 42, KEEL_NO_CACHE="1")

    def test_relocate_with_changed_declaration_read(self):
        original = "package provider\npub const VALUE: i64 = 41\npub fn keep() -> i64 { return 7 }\n"
        reader = READER.replace("{value}", "{VALUE}").replace("return value()", "return VALUE")
        self.native(self.project("a", original, reader), 41)
        changed = self.project("b", original.replace("41", "42"), reader)
        self.native(changed, 42)
        self.native(changed, 42, KEEL_NO_CACHE="1")

    def test_configuration_separates_object_namespaces(self):
        path = self.project("flags")
        self.native(path, 41, 3)
        self.native(path, 41, 3, "--verify-llvm")
        self.native(path, 41, 0, "--verify-llvm")
        self.native(path, 41, 3, RUNTIME_HEADER_ABI_SHA256="b" * 64)
        self.native(path, 41, 0)

    def test_kpri_sidecar_corrupt_version_mismatch_and_replay_parity(self):
        original = "package provider\npub const VALUE: i64 = 41\npub fn value() -> i64 { return VALUE }\n"
        path = self.project("kpri_recovery", original)
        self.native(path, 41, 3)
        snapshots = list((self.cache / "kpir").glob("*.kpri"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(list((self.cache / "kpir").glob("*.kpir")), [])
        snapshot = snapshots[0]
        valid = snapshot.read_bytes()
        self.assertEqual(valid[:6], b"KPRI\x01\x00")
        self.native(path, 41, 0)
        for damaged in (
            b"KPRI\x01\x00bad",
            valid[:70],
            valid[:4] + b"\x02\x00" + valid[6:],
            valid[:-1] + bytes([valid[-1] ^ 1]),
        ):
            snapshot.write_bytes(damaged)
            output = path / ("app.exe" if os.name == "nt" else "app")
            output.unlink(missing_ok=True)
            recovery = subprocess.run(
                [KOVA, "build", path, "--opt=0", "--timings", "--format=json", "-o", output],
                cwd=self.root, text=True, capture_output=True, timeout=120, env=self.env,
            )
            self.assertEqual(recovery.returncode, 0, recovery.stdout + recovery.stderr)
            self.assertIn("kova kpir invalidated ", recovery.stderr + recovery.stdout)
            self.assertEqual(subprocess.run([output], cwd=path, timeout=15).returncode, 41)
            self.assertEqual(snapshot.read_bytes(), valid)
            self.native(path, 41, 0)
        (path / "src/provider.kova").write_text(original.replace("41", "42"))
        self.native(path, 42, 2)
        self.native(path, 42, 0)
        self.native(path, 42, KOVA_KPIR_REPLAY="1")
        self.assertEqual(len(list((self.cache / "kpir").glob("*.kpir"))), 1)
        self.native(path, 42, 0, KOVA_KPIR_REPLAY="1")


if __name__ == "__main__":
    unittest.main()
