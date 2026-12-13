"""Exercise LLVM in-memory module emission and self-hosting."""

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_direct_x86_64_pir_diff import CompilerTest, ROOT, tool

sys.path.insert(0, str(ROOT / "tests"))
from migrated_l3.compiler_sidecar import stage_shared_bridge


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
        self.trace = dict(
            self.env, KOVA_LLVM_IR_TRACE="1", KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0", KEEL_CGU_COUNT="1",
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
        self.assertCountEqual(inputs, [f"{PIR_MODULE} cgu={index}/{cgus}" for index in range(cgus)])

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
                    for _ in range(2):
                        self.command(clang, f"--target={triple}", "-x", "ir", "-c", assembly, "-o", output)
                        data = output.read_bytes()
                        if triple == "x86_64-pc-windows-msvc":
                            # Foreign Clang writes wall time into COFF TimeDateStamp
                            # even with SOURCE_DATE_EPOCH. Keep native output strict.
                            data = data[:4] + bytes(4) + data[8:]
                        artifacts.append(data)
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
                    body = re.search(rf"(?ms)^define [^\n]*@keel_fn_shared\.sl\.{part}\([^\n]*\n(.*?)^}}", ir)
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

    def test_stage_two_and_three_are_byte_identical(self):
        build_dir = Path(os.environ.get("KOVA_BUILD_DIR", self.compiler.parent))
        response = build_dir / "keel_backend_libs.rsp"
        self.assertTrue(response.is_file(), f"missing self-link response file {response}")
        # Annotation provenance follows the compiler executable's enclosing
        # checkout. Keep the two stages alongside the current compiler build.
        scratch = tempfile.TemporaryDirectory(prefix="llvm-bootstrap-", dir=self.compiler.parent)
        self.addCleanup(scratch.cleanup)
        work = Path(scratch.name)
        # Keep both stages partitioned identically without serializing the two
        # full compiler builds into a single LLVM worker. Respect KEEL_CGU_JOBS.
        cgu_count = 8
        env = dict(
            self.trace, KEEL_BACKEND_RSP=str(response), KEEL_INSTALLED_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"), KEEL_KEEP_SELF_LINK_ARCHIVE="1",
            KEEL_CGU_COUNT=str(cgu_count), KEEL_CGU_MODE="consistent-hash", TMPDIR=str(work),
        )
        source = Path("compiler/kova_s1.kova")
        binary = work / ("kova.exe" if os.name == "nt" else "kova")
        intermediate = work / ("stage2.exe" if os.name == "nt" else "stage2")
        archive = work / "compiler.a"
        kir = work / "compiler.kir"

        def build(compiler, stage):
            log = work / f"{stage}.log"
            with log.open("wb") as output:
                result = subprocess.run(
                    [compiler, "build", source, "--release", "--self-link",
                     f"--keep-obj={archive}", f"--emit-kir={kir}", "-o", binary],
                    cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
                    timeout=1200 if sys.platform == "darwin" else 900,
                )
            if result.returncode:
                tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
                self.fail(f"{stage} compiler {compiler} exited {result.returncode}\n{tail}")
            digests = {}
            for artifact in (binary, archive, kir):
                with artifact.open("rb") as file:
                    digests[artifact.name] = hashlib.file_digest(file, "sha256").hexdigest()
            return digests, log.read_text(errors="replace")

        stage2, stage2_log = build(self.compiler, "stage2")
        shutil.copy2(binary, intermediate)
        stage_shared_bridge(self.compiler, intermediate)
        stage3, stage3_log = build(intermediate, "stage3")
        for stage, log in (("stage2", stage2_log), ("stage3", stage3_log)):
            with self.subTest(stage=stage):
                # Windows --release builds keep coroutine lowering in one CGU.
                self.assert_in_memory(log, cgus=1 if os.name == "nt" else cgu_count)
        self.assertEqual(stage2, stage3)


if __name__ == "__main__":
    unittest.main()
