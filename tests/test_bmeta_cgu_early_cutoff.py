"""Native CGU cache regressions. Run with KOVA_BIN pointing at Stage-1."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from migrated_l3.compiler_sidecar import stage_distribution_compiler


ROOT = Path(__file__).resolve().parents[1]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()
TRACE_PREFIX = "[cache-trace] "


class BmetaCguEarlyCutoffTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.checkout = self.work / "checkout"
        self.checkout.mkdir()
        self.cache = self.work / "cache"
        self.output = self.work / f"program{EXE}"
        self.compiler = COMPILER
        self.env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_CACHE_DIR": str(self.cache),
            "KOVA_CACHE_TRACE": "1",
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
            "KEEL_NOOP_FASTPATH": "0",
            "KEEL_NO_CACHE": "0",
            "KEEL_FRONTEND_CACHE": "1",
            "KEEL_CGU_CACHE": "1",
            "KEEL_CGU_COUNT": "auto",
            "KOVA_CGU_MODE": "auto",
            "KEEL_CGU_JOBS": "1",
        }
        for name in ("KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR", "KEEL_INSTALLED_ROOT",
                     "KEEL_KIR_LOCS", "KOVA_KIR_LOCS", "RUNTIME_HEADER_ABI_SHA256"):
            self.env.pop(name, None)
        self.assertTrue(COMPILER.is_file(), f"Set KOVA_BIN to Stage-1: {COMPILER}")
        response = COMPILER.with_name("keel_backend_libs.rsp")
        if response.is_file():
            self.env.setdefault("KEEL_BACKEND_RSP", str(response))
        self.write("mod.kova", 'Mod { name: "cutoff", paths: ["src"] }\n')

    def write(self, relative, contents, checkout=None):
        path = (checkout or self.checkout) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        return path

    def run_command(self, *command, cwd=None, env=None, status=0):
        result = subprocess.run(command, cwd=cwd or self.checkout, env=env or self.env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def build(self, checkout=None, compiler=None, opt="--opt=0", **overrides):
        self.output.unlink(missing_ok=True)
        return self.run_command(compiler or self.compiler, "build", ".", opt, "-o", self.output,
                                cwd=checkout, env={**self.env, **overrides})

    def use_bundled_sources(self):
        # @inline is internal to the compiler distribution.
        distribution = self.checkout
        self.compiler = stage_distribution_compiler(COMPILER, distribution)
        for tree in ("std", "runtime"):
            shutil.copytree(ROOT / tree, distribution / tree)
        std = distribution / "std"
        self.env.update(KEEL_INSTALLED_ROOT=str(distribution), KEEL_SOURCE_ROOT=str(distribution),
                        KEEL_STD_DIR=str(std), KOVA_STD_DIR=str(std))
        self.checkout = std / "fixture"
        self.write("mod.kova", 'Mod { name: "cutoff", paths: ["src"] }\n')

    def traces(self, result, layer):
        traces = [json.loads(line.removeprefix(TRACE_PREFIX))
                  for line in result.stderr.splitlines() if line.startswith(TRACE_PREFIX)]
        return [trace for trace in traces if trace["layer"] == layer]

    def counts(self, result):
        cgus = self.traces(result, "cgu")
        self.assertEqual(len(cgus), 1, result.stderr)
        trace, = cgus
        self.assertEqual(Path(trace["cache_root"]), self.cache)
        return trace["hits"], trace["misses"]

    def run_program(self, status):
        return self.run_command(self.output, status=status).stdout

    def assert_uncached_behavior(self, checkout, status, **options):
        expected = self.run_program(status)
        self.build(checkout, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0", **options)
        self.assertEqual(self.run_program(status), expected)

    def graph(self):
        upstream = self.write("src/provider.kova", """\
package provider
fn private_value() -> i64 { return 10 }
pub fn value() -> i64 { return private_value() }
""")
        self.write("src/client.kova", """\
package client
import provider.{value}
pub fn result() -> i64 {
    let mut total = value()
    let values: [2]i64 = [0, 0]
    for i in values { total += i }
    return total
}
""")
        imports = ["import client.{result}"]
        for i in range(24):
            module = f"sibling_{i:02}"
            self.write(f"src/{module}.kova",
                       f"package {module}\npub fn sibling_value_{i}() -> i64 {{ return {i} }}\n")
            imports.append(f"import {module}")
        main = "\n".join(imports) + "\n\nfn main() -> i64 { return result() }\n"
        self.write("src/main.kova", main)
        return upstream, main

    def test_emit_obj_with_unused_sysroot_package(self):
        # Hydration assigns an ID before the entry, but the DAG skips this package.
        provider = self.write("unused.kova", "package std.unused\npub fn value() -> i64 { return 42 }\n")
        bundle = self.work / "std.sysroot"
        self.run_command(self.compiler, "sysroot", "build", "--strict", "-o", bundle, provider)
        provider.unlink()
        env = dict(self.env, KOVA_STD_SYSROOT=str(bundle), KOVA_ZERO_KIR_TRACE="1")
        # A silently ignored archive would give the same one-package trace.
        probe = self.write("probe.kova", "package probe\nimport std.unused as u\n"
                           "fn main() -> i64 { return u.value() }\n")
        self.run_command(self.compiler, "check", probe, env=dict(env, KOVA_QUERY_CHECK="1"))
        entry = self.write("src/main.kova", "package app\nfn main() -> i64 { return 0 }\n")
        obj = self.work / "main.o"
        for expected in ("recomputed=1 green=0 cas_hits=0 cas_misses=1",
                         "recomputed=0 green=1 cas_hits=1 cas_misses=0"):
            obj.unlink(missing_ok=True)
            result = self.run_command(self.compiler, "build", entry, "--emit-obj", "-o", obj, env=env)
            self.assertGreater(obj.stat().st_size, 0)
            self.assertIn(f"[zero-kir] cmd=build pkgs=1 {expected}", result.stderr)

    def test_cross_worktree_private_edit_and_sibling_addition(self):
        upstream, main = self.graph()
        self.run_command("git", "init", "-q")
        self.run_command("git", "add", ".")
        self.run_command("git", "-c", "user.name=Cache Test", "-c", "user.email=cache@example.test",
                         "-c", "commit.gpgsign=false", "commit", "-qm", "Create cache fixture")
        other = self.work / "other-checkout"
        self.run_command("git", "worktree", "add", "-q", "--detach", other, "HEAD")

        self.assertEqual(self.counts(self.build()), (0, 27))
        self.assertEqual(self.counts(self.build(other, KOVA_CGU_MODE="per-module")), (27, 0))
        self.run_program(10)

        source = other / upstream.relative_to(self.checkout)
        source.write_text(source.read_text().replace("return 10", """
    let mut total = 17
    let values: [3]i64 = [0, 0, 1]
    for i in values { total += i }
    return total
"""))
        # Keep the same body representation across the edit. The uncached
        # comparison below independently checks the direct PIR path.
        hits, misses = self.counts(self.build(other))
        self.assertEqual((hits, misses), (26, 1))
        self.assertGreaterEqual(hits / (hits + misses), 0.95)
        self.assert_uncached_behavior(other, 18)

        self.write("src/aaa_added.kova", """\
package aaa_added
pub struct Added { value: i64 }
pub fn new_value() -> i64 { return Added { value: 99 }.value }
""", other)
        self.write("src/main.kova", "import aaa_added\n" + main, other)
        self.assertEqual(self.counts(self.build(other)), (27, 1))
        self.run_program(18)

    def test_consistent_hash_preserves_other_buckets(self):
        _, main = self.graph()
        options = {"KOVA_CGU_MODE": "consistent-hash", "KEEL_CGU_COUNT": "8"}
        self.assertEqual(self.counts(self.build(**options)), (0, 8))
        self.write("src/aaa_added.kova", "package aaa_added\npub fn new_value() -> i64 { return 99 }\n")
        self.write("src/main.kova", "import aaa_added\n" + main)
        self.assertEqual(self.counts(self.build(**options)), (7, 1))
        self.assert_uncached_behavior(self.checkout, 10, **options)

    def test_unrelated_module_rename_preserves_other_cgus(self):
        _, main = self.graph()
        self.assertEqual(self.counts(self.build()), (0, 27))
        original = self.checkout / "src/sibling_07.kova"
        source = original.read_text(encoding="utf-8")
        original.unlink()
        self.write("src/renamed_07.kova", source.replace("package sibling_07", "package renamed_07"))
        self.write("src/main.kova", main.replace("import sibling_07", "import renamed_07"))
        self.assertEqual(self.counts(self.build()), (26, 1))
        self.run_program(10)

    def test_private_closure_stays_with_its_module(self):
        upstream, _ = self.graph()
        client = self.checkout / "src/client.kova"
        client.write_text(client.read_text(encoding="utf-8").replace("    let mut total = value()", """\
    let starting = value()
    let preserve = |extra: i64| -> i64 { return starting + extra }
    let mut total = preserve(0)"""), encoding="utf-8")
        self.assertEqual(self.counts(self.build()), (0, 27))
        self.run_program(10)
        upstream.write_text(upstream.read_text(encoding="utf-8").replace("return 10", """
    let add_one = |value: i64| -> i64 { return value + 1 }
    return add_one(17)
"""), encoding="utf-8")
        self.assertEqual(self.counts(self.build()), (26, 1))
        self.assert_uncached_behavior(self.checkout, 18)

    def test_frontend_patch_preserves_scoped_closure_symbols(self):
        provider = """\
package provider
fn shifted(x: i64) -> i64 { return x }
pub fn answer() -> i64 {
    let a = |x: i64| -> i64 { return x + 1 }
    let b = |x: i64| -> i64 { return x + 2 }
    let c = |x: i64| -> i64 { return x + 3 }
    let d = |x: i64| -> i64 { return x + 4 }
    return d(c(b(a(0))))
}
"""
        self.write("src/provider.kova", provider)
        self.write("src/main.kova", "import provider.{answer}\nfn main() -> i64 { return answer() }\n")
        kir = self.work / "closures.kir"
        env = {**self.env, "KEEL_KIR_LOCS": "2"}

        def build(**overrides):
            result = self.run_command(COMPILER, "build", ".", "--opt=0", "-o", self.output,
                                      "--timings", "--format=json", f"--emit-cbpir={kir}",
                                      env={**env, **overrides})
            timings = json.loads(result.stdout.splitlines()[-1])
            symbols = re.findall(r"\$closure\.\d+", kir.read_text(encoding="utf-8"))
            self.assertEqual(len(set(symbols)), 4)
            return timings, symbols

        build()
        self.write("src/provider.kova", provider.replace("return x + 1", "return x + 5"))
        timings, warm = build()
        self.assertEqual(timings["frontend_patch_hits"], 1)
        self.run_program(14)
        _, clean = build(KEEL_FRONTEND_CACHE="0")
        self.assertEqual(warm, clean)

        moved = provider.replace("    let a = |x: i64| -> i64 { return x + 1 }\n", "")
        moved = moved.replace("fn shifted(x: i64) -> i64 { return x }", """\
fn shifted(x: i64) -> i64 {
    let a = |value: i64| -> i64 { return value + 1 }
    return a(x)
}
""")
        self.write("src/provider.kova", moved.replace("a(0)", "shifted(0)"))
        timings, rebuilt = build()
        self.assertEqual(timings["frontend_patch_hits"], 0)
        self.assertEqual(timings["frontend_invalidations"], 1)
        self.run_program(10)
        _, clean = build(KEEL_FRONTEND_CACHE="0")
        self.assertEqual(rebuilt, clean)

    def test_only_referenced_shared_bodies_invalidate_callers(self):
        self._only_referenced_shared_bodies_invalidate_callers()

    def test_default_pir_only_referenced_shared_bodies_invalidate_callers(self):
        self.env.pop("KEEL_FRONTEND_CACHE")
        self._only_referenced_shared_bodies_invalidate_callers()

    def _only_referenced_shared_bodies_invalidate_callers(self):
        self.use_bundled_sources()
        provider = """\
package provider
@inline(.always)
pub fn used() -> i64 { return 10 }
@inline(.always)
pub fn unused() -> i64 { return 20 }
pub fn generic[T](value: T) -> T {
    let _version = 30
    return value
}
pub fn plain() -> i64 { return 1 }
"""
        self.write("src/provider.kova", provider)
        for module, expression in (("inline_client", "used()"), ("generic_client", "generic(2)"),
                                   ("plain_client", "plain()")):
            symbol = expression.split("(")[0]
            self.write(f"src/{module}.kova", f"package {module}\nimport provider.{{{symbol}}}\n"
                       f"pub fn {module}_value() -> i64 {{ return {expression} }}\n")
        self.write("src/main.kova", """\
import inline_client.{inline_client_value}
import generic_client.{generic_client_value}
import plain_client.{plain_client_value}
fn main() -> i64 { return inline_client_value() + generic_client_value() + plain_client_value() }
""")
        self.assertEqual(self.counts(self.build()), (0, 5))
        for old, new, counts, status in (
            ("return 20", "return 21", (4, 1), 13),
            ("return 10", "return 11", (3, 2), 14),
            ("_version = 30", "_version = 31", (3, 2), 14),
            ("return 1 }", "return 3 }", (4, 1), 16),
        ):
            with self.subTest(edit=new):
                provider = provider.replace(old, new)
                self.write("src/provider.kova", provider)
                self.assertEqual(self.counts(self.build()), counts)
                self.run_program(status)
        self.write("src/provider.kova", provider + "pub fn new_export() -> i64 { return 0 }\n")
        self.assertEqual(self.counts(self.build()), (1, 4))
        self.assert_uncached_behavior(self.checkout, 16)

    def test_closure_location_tracks_its_own_source(self):
        provider = """\
package provider
pub fn value() -> i64 {
    let closure = |x: i64| -> i64 { return x + 1 }
    return closure(9)
}
"""
        self.write("src/provider.kova", provider)
        sibling = "package sibling\npub fn other() -> i64 { return 1 }\n"
        self.write("src/sibling.kova", sibling)
        self.write("src/main.kova", "import provider.{value}\nimport sibling\n"
                   "fn main() -> i64 { return value() }\n")
        options = {"KEEL_KIR_LOCS": "3"}
        self.assertEqual(self.counts(self.build(**options)), (0, 3))
        self.write("src/sibling.kova", "\n" + sibling)
        self.assertEqual(self.counts(self.build(**options)), (2, 1))

        self.write("src/provider.kova", provider.replace("    let closure", "\n    let closure"))
        self.assertEqual(self.counts(self.build(**options)), (2, 1))
        self.run_program(10)
        kir = self.work / "located.kir"
        self.run_command(COMPILER, "build", ".", "--opt=0", "-o", self.output, f"--emit-cbpir={kir}",
                         env={**self.env, **options})
        self.assertRegex(kir.read_text(encoding="utf-8"), r"; @loc \d+ 4 \d+\nFN \$closure\.\d+ ")

    def test_specialized_closures_keep_identical_locations(self):
        self.write("src/main.kova", """\
fn through_closure[T](value: T) -> T {
    let identity = |x: i64| -> i64 { return x }
    if identity(1) == 1 { return value }
    return value
}
fn main() -> i64 {
    if through_closure(true) { return through_closure(10) }
    return 0
}
""")
        kir = self.work / "specialized.kir"
        self.run_command(COMPILER, "build", ".", "--opt=0", "-o", self.output, f"--emit-cbpir={kir}",
                         env={**self.env, "KEEL_KIR_LOCS": "3"})
        locations = re.findall(r"; @loc (\d+ 2 \d+)\nFN \$closure\.\d+ ", kir.read_text(encoding="utf-8"))
        self.assertEqual(len(locations), 2)
        self.assertEqual(locations[0], locations[1])
        self.run_program(10)

    def test_inline_body_keys_transitive_private_constants(self):
        self.use_bundled_sources()
        provider = """\
package provider
const PRIVATE_BASE: i64 = 10
const PRIVATE_RESULT: i64 = PRIVATE_BASE + 1
@inline(.always)
pub fn value() -> i64 { return PRIVATE_RESULT }
"""
        self.write("src/provider.kova", provider)
        self.write("src/client.kova", "package client\nimport provider.{value}\n"
                   "pub fn result() -> i64 { return value() }\n")
        self.write("src/main.kova", "import client.{result}\nfn main() -> i64 { return result() }\n")
        self.assertEqual(self.counts(self.build()), (0, 3))
        self.run_program(11)
        self.write("src/provider.kova", provider.replace("= 10", "= 20"))
        self.assertEqual(self.counts(self.build()), (1, 2))
        self.assert_uncached_behavior(self.checkout, 21)

    def test_producer_content_and_runtime_header_abi_are_independent(self):
        self._producer_content_and_runtime_header_abi_are_independent()

    def test_default_pir_producer_content_and_runtime_header_abi_are_independent(self):
        self.env.pop("KEEL_FRONTEND_CACHE")
        self._producer_content_and_runtime_header_abi_are_independent()

    def _producer_content_and_runtime_header_abi_are_independent(self):
        self.graph()
        abi = {"RUNTIME_HEADER_ABI_SHA256": "a" * 64}
        different_abi = {"RUNTIME_HEADER_ABI_SHA256": "b" * 64}
        self.assertEqual(self.counts(self.build(**abi)), (0, 27))
        self.assertEqual(self.counts(self.build(**different_abi)), (0, 27))
        self.assertEqual(self.counts(self.build(**abi)), (27, 0))

        producer = self.work / COMPILER.name
        shutil.copy2(COMPILER, producer)
        for pattern in ("libkova_llvm_bridge.*", "kova_llvm_bridge.dll"):
            for library in COMPILER.parent.glob(pattern):
                shutil.copy2(library, self.work / library.name)
        self.assertEqual(self.counts(self.build(compiler=producer, **abi)), (27, 0))
        if sys.platform == "darwin":
            self.run_command("codesign", "--force", "--sign", "-", "--identifier",
                             "keel.cache.producer.test", producer)
        else:
            with producer.open("ab") as executable:
                executable.write(b"CGU producer identity test\n")
        self.assertNotEqual(producer.read_bytes(), COMPILER.read_bytes())
        self.assertEqual(self.counts(self.build(compiler=producer, **abi)), (0, 27))
        self.assertEqual(self.counts(self.build(compiler=producer, **abi)), (27, 0))
        self.run_program(10)

    def test_type_and_extern_consumers_key_their_owners(self):
        declarations = (
            ("types", "pub struct Item { pub value: i64 }", "Item",
             "Item { value: 7 }.value"),
            ("foreign", 'pub extern "C" fn abs(value: i32) -> i32', "abs",
             "builtin.to[i64](unsafe { abs(-3) })"),
        )
        for package, declaration, symbol, expression in declarations:
            self.write(f"src/{package}.kova", f"package {package}\n{declaration}\npub const VERSION: i64 = 1\n")
            effects = "@io\n" if package == "foreign" else ""
            self.write(f"src/{package}_client.kova", f"package {package}_client\n"
                       f"import {package}.{{{symbol}}}\n{effects}"
                       f"pub fn {package}_value() -> i64 {{ return {expression} }}\n")
        self.write("src/main.kova", "import types_client.{types_value}\nimport foreign_client.{foreign_value}\n"
                   "@io\nfn main() -> i64 { return types_value() + foreign_value() }\n")
        options = {"KEEL_FRONTEND_CACHE": "0"}
        self.assertEqual(self.counts(self.build(**options)), (0, 3))
        for package, _, _, _ in declarations:
            with self.subTest(package=package):
                source = self.checkout / f"src/{package}.kova"
                source.write_text(source.read_text(encoding="utf-8").replace("= 1", "= 2"), encoding="utf-8")
                self.assertEqual(self.counts(self.build(**options)), (2, 1))
                self.run_program(10)

    def test_dyn_coercion_keys_the_impl_package(self):
        self.write("src/api.kova", """\
package api
pub trait Read { fn read(self) -> i64; }
""")
        impl = self.write("src/provider.kova", """\
package provider
import api.{Read}
pub struct Item { pub value: i64 }
impl Read for Item { fn read(self) -> i64 { return self.value } }
pub const VERSION: i64 = 1
""")
        self.write("src/client.kova", """\
package client
import api.{Read}
import provider.{Item}
pub fn result() -> i64 {
    let view: dyn Read = Item { value: 10 }
    return view.read()
}
""")
        self.write("src/main.kova", "import client.{result}\nfn main() -> i64 { return result() }\n")
        options = {"KEEL_FRONTEND_CACHE": "0"}
        self.assertEqual(self.counts(self.build(**options)), (0, 3))
        impl.write_text(impl.read_text(encoding="utf-8").replace("= 1", "= 2"), encoding="utf-8")
        self.assertEqual(self.counts(self.build(**options)), (0, 3))
        self.run_program(10)

    def test_runtime_header_fallback_tracks_content(self):
        self.graph()
        self.assertEqual(self.counts(self.build()), (0, 27))
        toolchain = self.work / "toolchain"
        (toolchain / "std").mkdir(parents=True)
        relative = Path("runtime/abi/include/kova/runtime")
        headers = toolchain / relative
        shutil.copytree(ROOT / relative, headers)
        options = {"KEEL_SOURCE_ROOT": str(toolchain), "KEEL_INSTALLED_ROOT": str(toolchain),
                   "KEEL_CACHE_ACCEL": "1", "KEEL_NOOP_FASTPATH": "1", "KEEL_VERIFY_MIDEND": "0"}
        self.assertEqual(self.counts(self.build(**options)), (27, 0))
        warm = self.build(**options)
        self.assertEqual([trace["hits"] for trace in self.traces(warm, "noop")], [1], warm.stderr)
        with (headers / "rt_types.h").open("a", encoding="utf-8") as stream:
            stream.write("\n/* Test runtime ABI header fingerprint. */\n")
        self.assertEqual(self.counts(self.build(**options)), (0, 27))
        warm = self.build(**options)
        self.assertEqual([trace["hits"] for trace in self.traces(warm, "noop")], [1], warm.stderr)
        self.run_program(10)

    @unittest.skipIf(os.name == "nt", "release CGUs are disabled for COFF")
    def test_release_keeps_merged_cgus(self):
        self.graph()
        for opt in ("--opt=2", "--opt=3"):
            with self.subTest(opt=opt):
                self.assertEqual(self.counts(self.build(opt=opt, KOVA_CGU_MODE="per-module")), (0, 4))
                self.assertEqual(self.counts(self.build(opt=opt, KOVA_CGU_MODE="per-module")), (4, 0))
                self.assertEqual(self.counts(self.build(opt=opt)), (4, 0))
                self.run_program(10)


if __name__ == "__main__":
    unittest.main()
