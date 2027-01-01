# verify_cmd: cmake --build build/l1-cpu --target kova kova_llvm_bridge_abi_tests && ctest --test-dir build/l1-cpu -R kova_llvm_bridge --output-on-failure && KOVA_BIN="$PWD/build/l1-cpu/self-hosted-bin/kova" python3 -B tests/cli/test_rfc04_p3a_simd_cpu.py && git diff --check -- compiler/backend/llvm/bridge/cbpir_wire.h
"""RFC-04 P3a coverage for CPU selection and portable scalar SIMD fallback."""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Rfc04P3aSimdCpuTests(unittest.TestCase):
    def run_kova(self, work, *args, status=0):
        result = subprocess.run([str(KOVA), *map(str, args)], cwd=work,
                                capture_output=True, text=True, timeout=300)
        # Release SDKs can link only the host LLVM family and WebAssembly.
        if ("--emit-llvm" in args and "No available targets are compatible with triple" in result.stderr
                and any(str(arg).startswith("--target=") for arg in args)):
            self.skipTest(result.stderr.strip())
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def test_cpu_attribute_and_simd_splat_ctz(self):
        source = r'''
fn main() -> i64 {
    let lanes: u8x16 = builtin.splat_u8x16(7)
    assert(lanes[0] == 7)
    assert(builtin.ctz_u16(16) == 4)
    return 0
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-rfc04-p3a-") as directory:
            work = Path(directory)
            entry = work / "main.kova"
            entry.write_text(source, encoding="utf-8")
            generic = self.run_kova(work, "check", "--emit-llvm", "--cpu=generic", entry).stdout
            self.assertIn('"target-cpu"="generic"', generic)
            self.assertIn('"target-features"', generic)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-cpu-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.entry = self.work / "main.kova"
        self.entry.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")

    def assert_trap(self, body, message):
        self.entry.write_text("fn main() -> i64 {\n" + body + "\nreturn 0\n}\n")
        result = self.run_kova(self.work, "run", self.entry, status=101)
        self.assertIn(message, result.stderr)

    def test_direct_simd_window_traps(self):
        for kind, value in (("i32", "-1"), ("i64", "0"), ("u64", "4294967296")):
            for op in ("load", "store"):
                with self.subTest(kind=kind, op=op):
                    body = f"let data: []mut u8 = [1, 2]\nlet offset: {kind} = {value}\n"
                    body += ("let _ = builtin.load_u8x16(data, offset)" if op == "load" else
                             "builtin.store_u8x16(data, offset, builtin.splat_u8x16(9))")
                    self.assert_trap(body, "slice index out of bounds")

    def test_simd_shift_count_traps(self):
        for expr in ("builtin.shl_u32x4(v, 32)", "builtin.lshr_u32x4(v, wide)",
                     "v << wide", "v >> counts", "builtin.shl_u32x4(v, counts)"):
            with self.subTest(expr=expr):
                self.assert_trap(f"""
let v = builtin.splat_u32x4(7)
let wide: u64 = 4294967296
let counts: u32x4 = [0, 1, 31, 32]
let _ = {expr}
""", "shift count out of bounds")

    def profile(self, command, *options):
        ir = self.run_kova(self.work, command, "--emit-llvm", *options, self.entry).stdout
        definitions = re.findall(r"^define .* #([0-9]+).*", ir, re.M)
        self.assertTrue(definitions, ir[:500])
        profiles = set()
        for group in set(definitions):
            attrs = re.search(rf"^attributes #{group} = .*", ir, re.M).group()
            self.assertIn('"target-features"', attrs)
            profiles.add(re.search(r'"target-cpu"="([^"]+)"', attrs).group(1))
        self.assertEqual(len(profiles), 1)
        return profiles.pop()

    def test_x86_profiles_and_release_object(self):
        target = "--target=x86_64-unknown-linux-gnu"
        for cpu in ("generic", "x86-64-v2", "x86-64-v3", "x86-64-v4"):
            with self.subTest(cpu=cpu):
                self.assertEqual(self.profile("check", target, "--cpu=" + cpu), cpu)
        self.assertEqual(self.profile("check", target), "generic")
        self.assertEqual(self.profile("check", target, "-O2"), "x86-64-v2")
        self.assertEqual(self.profile("build", target, "--release", "--emit-obj",
                                      "-o", "release.o"), "x86-64-v2")
        self.assertTrue((self.work / "release.o").is_file())

    def test_apple_profiles(self):
        target = "--target=aarch64-apple-macosx"
        self.assertEqual(self.profile("check", target, "--cpu=apple-m2"), "apple-m2")
        self.assertEqual(self.profile("check", target, "--release"), "apple-m1")

    def test_arm_release_architecture_feature(self):
        for triple in ("aarch64-unknown-linux-gnu", "aarch64-pc-windows-msvc"):
            with self.subTest(triple=triple):
                ir = self.run_kova(self.work, "check", "--release", "--emit-llvm",
                                   "--target=" + triple, self.entry).stdout
                self.assertIn('"target-features"="+v8.2a"', ir)

    def test_wasm_release_is_generic(self):
        for arch in ("wasm32", "wasm64"):
            with self.subTest(arch=arch):
                self.assertEqual(self.profile("check", "--release",
                                              f"--target={arch}-unknown-unknown"), "generic")

    def test_native_commands_and_run_default(self):
        native = self.profile("check", "--cpu=native")
        self.assertEqual(self.profile("run"), native)
        for command in ("build", "run", "test", "compile"):
            with self.subTest(command=command):
                self.run_kova(self.work, command, "--cpu=native", self.entry)

    def test_manifest_and_override(self):
        manifest = self.work / "mod.kova"
        target = "--target=x86_64-unknown-linux-gnu"
        for text in ('Mod { name: "probe", cpu: "x86-64-v3" }',
                     'Mod { name: "probe" }\n[build]\ncpu = "x86-64-v3"',
                     'Mod { name: "probe" }\n[build]\n// comment\ncpu = "x86-64-v3"'):
            with self.subTest(text=text):
                manifest.write_text(text, encoding="utf-8")
                self.assertEqual(self.profile("check", target, "--release"), "x86-64-v3")
                self.assertEqual(self.profile("check", target, "--cpu=generic"), "generic")

    def test_manifest_rejects_preceding_build_fields_and_unmatched_closers(self):
        manifest = self.work / "mod.kova"
        target = "--target=x86_64-unknown-linux-gnu"
        for text, expected_err, fallback_profile in (
            ('Mod { name: "probe" }\n[build]\nfoo = "bar"\ncpu = "x86-64-v3"\n',
             "tidy: mod.kova:2:1: invalid or duplicate capabilities table", None),
            ('Mod { name: "probe" }}\ncpu = "x86-64-v3"\n',
             "tidy: mod.kova:1:22: expected identifier", "x86-64-v2"),
            ('Mod { name: "probe" }]\ncpu = "x86-64-v3"\n',
             "tidy: mod.kova:1:22: expected identifier", "x86-64-v2"),
        ):
            with self.subTest(text=text):
                manifest.write_text(text, encoding="utf-8")
                result = self.run_kova(self.work, "tidy", "--json", status=2)
                self.assertEqual(result.stderr.strip(), expected_err)
                if fallback_profile is not None:
                    self.assertEqual(self.profile("check", target, "--release"), fallback_profile)

    def test_tidy_preserves_cpu_and_suffix(self):
        manifest = self.work / "mod.kova"
        for field, suffix in (('cpu: "native",', '\n// preserved\n'),
                              ('', '\n[build]\ncpu = "native"\n'),
                              ('', '\n[build]\n// comment\ncpu = "native"\n')):
            with self.subTest(field=field):
                manifest.write_text('Mod { name: "probe", ' + field +
                                    ' deps: .{ unused: .{ path: "../unused" } }, }' + suffix)
                self.run_kova(self.work, "tidy", "--json")
                rewritten = manifest.read_text()
                self.assertNotIn("unused", rewritten)
                self.assertTrue(rewritten.endswith(suffix), rewritten)
                self.assertEqual(rewritten.count('"native"'), 1)
                self.run_kova(self.work, "tidy", "--json")
                self.assertEqual(manifest.read_text(), rewritten)

    def test_object_cache_schema_excludes_pre_fix_simd_objects(self):
        source = (ROOT / "compiler/kova_query_build.kova").read_text(encoding="utf-8")
        key = source.split("fn qbuild_shard_cache_key_ext(", 1)[1].split("\n}", 1)[0]
        schema = re.search(r'"kova-m31-obj-v(\d+)\\n"', key)
        self.assertIsNotNone(schema)
        # v6 objects can omit SIMD window and shift-count traps.
        self.assertGreaterEqual(int(schema.group(1)), 7)

    def test_cpu_switch_invalidates_object_and_link_caches(self):
        cache = self.work / "cache"
        cache.mkdir()

        def build(cpu):
            self.run_kova(self.work, "build", "--emit-obj", "--backend=llvm",
                          "--global-cache-dir=" + str(cache), "--cpu=" + cpu,
                          "-o", "probe.o", self.entry)
            objects = set((cache / "m22-obj").rglob("*.o"))
            links = {p.read_bytes() for p in (cache / "m22-link").glob("*.fp")}
            self.assertTrue(objects and links)
            return objects, links

        with patch.dict(os.environ, KOVA_NO_CACHE="0"):
            generic_objects, generic_links = build("generic")
            native_objects, native_links = build("native")
            self.assertTrue(native_objects - generic_objects)
            self.assertNotEqual(native_links, generic_links)
            self.assertEqual(build("native"), (native_objects, native_links))

    def test_builtin_bench_cpu(self):
        def bench(*args):
            result = self.run_kova(self.work, "bench", "--runs", "1", self.entry, "--warmup=0", "--json", *args)
            return json.loads(result.stdout)["target_cpu"]

        with patch.dict(os.environ, KOVA_TOOL_PATH=""):
            self.assertEqual(bench(), "native")
            (self.work / "mod.kova").write_text('Mod { name: "probe", cpu: "generic" }')
            self.assertEqual(bench(), "generic")
            self.assertEqual(bench("--cpu=native"), "native")

    @unittest.skipIf(os.name == "nt", "POSIX plugin fixture")
    def test_bench_cpu_forwarding(self):
        plugin = self.work / "kova-bench"
        plugin.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
        plugin.chmod(0o755)
        with patch.dict(os.environ, KOVA_TOOL_PATH=str(self.work),
                        PATH=str(self.work) + os.pathsep + os.environ["PATH"]):
            def bench(*args):
                return self.run_kova(self.work, "bench", self.entry, *args).stdout.splitlines()
            self.assertEqual(bench("--", "arg")[1:], ["--cpu=native", "--", "arg"])
            self.assertEqual(bench("--target=wasm32-unknown-unknown")[-1], "--cpu=generic")
            (self.work / "mod.kova").write_text('Mod { name: "probe", cpu: "generic" }')
            self.assertEqual(bench()[-1], "--cpu=generic")
            self.assertEqual(bench("--cpu=native")[1:], ["--cpu=native"])


if __name__ == "__main__":
    unittest.main()
