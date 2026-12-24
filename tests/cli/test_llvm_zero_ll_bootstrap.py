"""Exercise LLVM in-memory module emission and self-hosting."""

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import unittest

from test_direct_x86_64_pir_diff import CompilerTest, ROOT, tool


PIR_MODULE = "kova llvm input: pir-module"
ASSEMBLY = "kova llvm input: assembly"
TARGETS = (
    ("x86_64-unknown-linux-gnu", bytes.fromhex("7f454c46"), "EM_X86_64", ()),
    ("aarch64-unknown-linux-gnu", bytes.fromhex("7f454c46"), "EM_AARCH64", ()),
    ("arm64-apple-darwin", bytes.fromhex("cffaedfe"), "ARM64", ()),
    ("x86_64-pc-windows-msvc", bytes.fromhex("6486"), "IMAGE_FILE_MACHINE_AMD64", ()),
    ("wasm32-unknown-unknown", bytes.fromhex("0061736d"), "wasm32", ("--freestanding-archive",)),
)

NATIVE_TRIPLES = {
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("Darwin", "arm64"): "arm64-apple-darwin",
    ("Windows", "x86_64"): "x86_64-pc-windows-msvc",
}


def native_triple():
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    if platform.system() == "Linux" and arch == "arm64":
        arch = "aarch64"
    return NATIVE_TRIPLES.get((platform.system(), arch))


class LlvmZeroLlBootstrap(CompilerTest):
    def setUp(self):
        cache_dir = str(self.directory / "cache")
        self.env = dict(
            type(self).env,
            KOVA_CACHE_DIR=cache_dir,
            KEEL_CACHE_DIR=cache_dir,
            KOVA_GLOBAL_CACHE_DIR=cache_dir,
            KEEL_GLOBAL_CACHE_DIR=cache_dir,
        )
        self.trace = dict(
            self.env,
            KOVA_LLVM_IR_TRACE="1",
            KOVA_NO_CACHE="1",
            KEEL_NO_CACHE="1",
            KOVA_FRONTEND_CACHE="0",
            KEEL_FRONTEND_CACHE="0",
            KOVA_CGU_CACHE="0",
            KEEL_CGU_CACHE="0",
            KOVA_CACHE_ACCEL="0",
            KEEL_CACHE_ACCEL="0",
            KOVA_CGU_COUNT="1",
            KEEL_CGU_COUNT="1",
        )
        self.source = self.directory / "scalar.kova"
        self.source.write_text("""\
package llvm_zero_ll

@export("test_fold")
pub fn fold(value: u64, mask: u64) -> u64 { return (value & mask) ^ 42 }

@export("test_signed_min")
pub fn signed_min() -> i64 { return -9223372036854775808 }
""", encoding="utf-8")

    def assert_in_memory(self, log, cgus=1):
        inputs = [line for line in log.splitlines() if line.startswith("kova llvm input: ")]
        self.assertNotIn(ASSEMBLY, log)
        self.assertNotRegex(log, r"(?m)^kova llvm input: .*\.ll(?:\s|$)")
        self.assertGreaterEqual(len(inputs), cgus)
        self.assertTrue(inputs, "LLVM trace did not record an in-memory input")

        monolithic = []
        per_package = []
        for line in inputs:
            match = re.fullmatch(rf"{re.escape(PIR_MODULE)} cgu=(\d+)/(\d+)", line)
            self.assertIsNotNone(match, line)
            index, count = (int(value) for value in match.groups())
            if count == 1 and index == 0:
                per_package.append(line)
            else:
                monolithic.append((index, count))

        if per_package and not monolithic:
            self.assertEqual(len(per_package), len(inputs))
        else:
            self.assertFalse(per_package, "mixed monolithic and per-package CGU traces")
            self.assertCountEqual(monolithic, [(index, cgus) for index in range(cgus)])

    def test_trace_disables_all_compilation_caches(self):
        for key in (
            "KOVA_NO_CACHE", "KEEL_NO_CACHE",
            "KOVA_CGU_CACHE", "KEEL_CGU_CACHE",
            "KOVA_FRONTEND_CACHE", "KEEL_FRONTEND_CACHE",
            "KOVA_CACHE_ACCEL", "KEEL_CACHE_ACCEL",
        ):
            with self.subTest(key=key):
                expected = "1" if key.endswith("_NO_CACHE") else "0"
                self.assertEqual(self.trace[key], expected)
        expected_cache = str(self.directory / "cache")
        for key in ("KOVA_CACHE_DIR", "KEEL_CACHE_DIR", "KOVA_GLOBAL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR"):
            with self.subTest(key=key):
                self.assertEqual(self.trace[key], expected_cache)

    def test_debug_parallel_deep_left_operands(self):
        # A Debug compiler used to recurse through lil_expr + lil_operand
        # for every operator, exhausting an 8 MiB CGU worker stack.
        source = self.directory / "left_spine.kova"
        output = self.directory / ("spine.exe" if os.name == "nt" else "spine")
        chain = "x" + " + x - 1" * 64
        functions = "\n".join(f"fn deep{i}(x: i64) -> i64 {{ return {chain} }}" for i in range(8))
        checks = "\n".join(f"    assert_eq(deep{i}(2), 66)" for i in range(8))
        source.write_text(functions + """
fn observe(n: i64) -> i64 { println(f"seen {n}"); return n }
fn skipped() -> bool { println("unexpected"); return false }
fn rotate(x: u64) -> u64 { return ((x << 8) | (x >> 56)) | 1 }
fn main() -> i64 {
""" + checks + """
    assert_eq(observe(10) - observe(3) - observe(2), 5)
    assert((true || skipped()) && true)
    assert((false && skipped()) || true)
    let n: i64 = 1
    assert_eq(n.wrapping_add(3).wrapping_mul(2) - 1, 7)
    assert(rotate(1) == 257)
    return 0
}
""", encoding="utf-8")
        env = dict(
            self.trace,
            KOVA_CGU_MODE="consistent-hash",
            KOVA_CGU_COUNT="4",
            KEEL_CGU_COUNT="4",
            KOVA_CGU_JOBS="3",
            KEEL_CGU_JOBS="3",
        )
        trace = self.command(self.compiler, "build", source, "--verify-llvm", "-O0", "-o", output,
                             env=env, read=True)
        self.assert_in_memory(trace, cgus=4)
        self.assertEqual(self.command(output, read=True).splitlines(), ["seen 10", "seen 3", "seen 2"])
        ir = self.command(self.compiler, "check", source, "--emit-llvm", "-O0", read=True)
        self.assertIn("call i64 @llvm.fshl.i64", ir)

    def test_release_native_link_builds_a_module_in_memory(self):
        source = self.directory / "main.kova"
        source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        output = self.directory / ("scalar.exe" if os.name == "nt" else "scalar")
        trace = self.command(
            self.compiler, "build", source, "--release", "-o", output,
            env=self.trace, read=True,
        )
        self.assertIn(PIR_MODULE, trace)
        self.assertNotIn(ASSEMBLY, trace)
        self.command(output)

    def test_five_target_objects_export_the_scalar_c_abi(self):
        readobj = tool("llvm-readobj")
        clang = tool("clang")
        self.assertIsNotNone(readobj, "LLVM 23 llvm-readobj is required")
        self.assertIsNotNone(clang, "LLVM 23 clang is required")
        for triple, magic, machine, flags in TARGETS:
            with self.subTest(triple=triple):
                output = self.directory / f"{triple}.o"
                artifacts = []
                if triple == native_triple() or flags:
                    for _ in range(2):
                        trace = self.command(
                            self.compiler, "build", self.source, "--backend=llvm", "-O2", "--emit-obj",
                            f"--target={triple}", *flags, "-o", output, env=self.trace, read=True,
                        )
                        self.assertIn(PIR_MODULE, trace)
                        self.assertNotIn(ASSEMBLY, trace)
                        artifacts.append(output.read_bytes())
                else:
                    # The bundled bridge can be built with only host and Wasm
                    # backends. The foreign-ABI inspector uses a target layout
                    # independently of the installed LLVM target machines.
                    ir = self.command(
                        self.compiler, "check", self.source, "--emit-llvm", "-O0", f"--target={triple}",
                        env=self.env, read=True,
                    )
                    assembly = self.directory / f"{triple}.ll"
                    assembly.write_text(ir, encoding="utf-8")
                    # Ask Clang to emit reproducible COFF instead of masking
                    # timestamp bytes after compilation. Keep native Kova's
                    # byte comparison independent of the foreign inspector.
                    coff = triple == "x86_64-pc-windows-msvc"
                    options = ("-Xclang", "-mno-incremental-linker-compatible") if coff else ()
                    for _ in range(2):
                        self.command(clang, f"--target={triple}", *options, "-x", "ir", "-c", assembly, "-o", output)
                        artifacts.append(output.read_bytes())
                        if coff:
                            self.assertEqual(artifacts[-1][4:8], bytes(4), "COFF TimeDateStamp")
                self.assertTrue(artifacts[0].startswith(magic))
                self.assertEqual(*artifacts)
                info = self.command(readobj, "--file-headers", "--symbols", output, read=True)
                self.assertIn(machine, info)
                self.assertRegex(info, r"Name: _?test_fold\b")
                self.assertRegex(info, r"Name: _?test_signed_min\b")

    def test_native_c_caller_observes_scalar_parameter_and_return_values(self):
        triple = native_triple()
        if triple is None or platform.system() == "Windows":
            self.skipTest("requires one of the native Linux or arm64 macOS ABIs")
        c_source = self.directory / "scalar_caller.c"
        c_source.write_text("""\
#include <stdint.h>

extern uint64_t test_fold(uint64_t value, uint64_t mask);
extern int64_t test_signed_min(void);

int main(void) {
    const uint64_t value = UINT64_C(0xfedcba9876543210);
    const uint64_t mask = UINT64_C(0xffff0000ffff0000);
    return test_fold(value, mask) != ((value & mask) ^ 42) || test_signed_min() != INT64_MIN;
}
""", encoding="utf-8")
        obj = self.directory / "scalar-native.o"
        trace = self.command(
            self.compiler, "build", self.source, "--backend=llvm", "-O2", "--emit-obj",
            f"--target={triple}", "-o", obj, env=self.trace, read=True,
        )
        self.assertIn(PIR_MODULE, trace)
        self.assertNotIn(ASSEMBLY, trace)
        executable = self.directory / "scalar_caller"
        self.command(shutil.which("clang") or "cc", c_source, obj, "-o", executable)
        self.command(executable)

    def test_emit_llvm_preserves_inspection_of_scalar_abi(self):
        ir = self.command(
            self.compiler, "check", self.source, "--emit-llvm", "-O2", env=self.trace, read=True,
        )
        self.assertIn(PIR_MODULE, ir)
        self.assertNotIn(ASSEMBLY, ir)
        self.assertRegex(ir, r"define [^\n]*i64 @test_fold\(i64")
        self.assertRegex(ir, r"define [^\n]*i64 @test_signed_min\(\)")
        self.assertIn("ret i64 -9223372036854775808", ir)
        self.assertIn("keel.abi.fingerprint", ir)

    def test_five_target_by_value_aggregate_abi(self):
        source = self.directory / "aggregate.kova"
        source.write_text("""\
package llvm_zero_ll_aggregate

@repr(.c)
pub struct Wide { a: i64, b: i64, c: i64 }

@export("test_relay_wide")
pub fn relay_wide(value: Wide) -> Wide { return value }
""", encoding="utf-8")
        for triple, _, _, _ in TARGETS:
            with self.subTest(triple=triple):
                ir = self.command(
                    self.compiler, "check", source, "--emit-llvm", "-O0", f"--target={triple}",
                    env=self.trace, read=True,
                )
                signature = re.search(r'(?m)^define [^\n]*@"?test_relay_wide"?\([^\n]*', ir)
                self.assertIsNotNone(signature, ir)
                self.assertIn("ptr sret(", signature[0])
                byval = triple in ("x86_64-unknown-linux-gnu", "wasm32-unknown-unknown")
                self.assertEqual("ptr byval(" in signature[0], byval, signature[0])
                self.assert_in_memory(ir)

    def test_imported_stackless_initializer_preserves_aggregate_and_tail(self):
        project = self.directory / "split_abi"
        provider = project / "src" / "provider"
        provider.mkdir(parents=True)
        (project / "mod.kova").write_text(
            'Mod { name: "split_abi", version: "0.1.0", paths: ["src", "mod.kova"] }\n'
        )
        # A 24-byte value crosses the AAPCS64 indirect argument threshold.
        (provider / "provider.kova").write_text("""package split_abi.provider
pub struct Triple { pub a: i64, pub b: i64, pub c: i64 }
pub fn resume_sum(t: Triple, tail: i64, op: fn(i64) -> i64) -> i64 {
    return t.a + t.b + t.c + op(tail)
}
""")
        (project / "src" / "main.kova").write_text("""package split_abi.app
import provider
fn caller() -> i64 {
    let t = Triple { a: 1, b: 2, c: 4 }
    return resume_sum(t, 8, |x: i64| { x * 2 })
}
fn main() -> void { print_i64(caller()) }
""")
        output = self.directory / ("aggregate.exe" if os.name == "nt" else "aggregate")
        for mode in ("--opt=0", "--release"):
            with self.subTest(mode=mode):
                self.command(self.compiler, "build", project, "--backend=llvm", mode,
                             "--global-cache-dir", project / "cache", "-o", output)
                self.assertEqual(self.command(output, read=True).splitlines(), ["23"])

    def test_stackless_coroutine_runs_in_release(self):
        source = self.coroutine_source()
        output = self.directory / ("stackless.exe" if os.name == "nt" else "stackless")
        log = self.command(
            self.compiler, "build", source, "--release", "--coro-mode=stackless", "-o", output,
            env=self.trace, read=True,
        )
        self.assertEqual(self.command(output, read=True).splitlines(), ["cleanup", "cleanup"])
        self.assert_in_memory(log)

    def coroutine_source(self):
        fixture = ROOT / "tests/conformance/coro_dual_entry.kova"
        source = self.directory / "stackless.kova"
        source.write_text(fixture.read_text(encoding="utf-8").replace("@inline(never)\n", ""), encoding="utf-8")
        return source

    def test_stackless_coroutine_resume_and_destroy_are_sanitized(self):
        source = self.coroutine_source()
        for sanitizer, prefix in (("address", "asan"), ("thread", "tsan")):
            with self.subTest(sanitizer=sanitizer):
                ir = self.command(
                    self.compiler, "check", source, "--emit-llvm", "-O2", "--coro-mode=stackless",
                    f"--sanitize={sanitizer}", env=self.trace, read=True,
                )
                for part in ("resume", "destroy"):
                    body = re.search(rf"(?ms)^define [^\n]*@kova_fn_shared\.sl\.{part}\([^\n]*\n(.*?)^}}", ir)
                    self.assertIsNotNone(body, f"missing coroutine {part} function")
                    self.assertIn(f"__{prefix}_", body[1])
                self.assert_in_memory(ir)

    def test_release_wasm_executable_builds_a_module_in_memory(self):
        source = self.directory / "wasm_main.kova"
        source.write_text("fn main() -> i64 { return 42 }\n", encoding="utf-8")
        output = self.directory / "executable.wasm"
        log = self.command(
            self.compiler, "build", source, "--release", "--target=wasm32-unknown-unknown", "-o", output,
            env=self.trace, read=True,
        )
        self.assertEqual(output.read_bytes()[:8], b"\0asm\x01\0\0\0")
        self.assert_in_memory(log)



if __name__ == "__main__":
    unittest.main()
