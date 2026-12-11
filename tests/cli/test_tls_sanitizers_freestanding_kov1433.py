"""KOV-1433 conformance at the Kova CLI and native/Wasm object boundaries."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class Kov1433Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-kov1433-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

    def run_command(self, *args, status=0, env=None):
        # Keep complete output available for IR/JSON assertions and report
        # only the tail when a command fails.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            result = subprocess.run(
                args, cwd=self.work, env=env, stdout=output, stderr=errors, timeout=120,
            )
            output.seek(0)
            errors.seek(0)
            stdout = output.read().decode(errors="replace")
            stderr = errors.read().decode(errors="replace")
        tail = "\n".join((stdout + stderr).splitlines()[-80:])
        if status is None:
            self.assertNotEqual(result.returncode, 0, tail)
        else:
            self.assertEqual(result.returncode, status, tail)
        return stdout, stderr

    def source(self, code, name="probe.kova"):
        path = self.work / name
        path.write_text(code, encoding="utf-8")
        return path

    def diagnostic(self, code, expected):
        source = self.source(code)
        stdout, _ = self.run_command(self.compiler, "check", "--emit-sema-json", source, status=1)
        diagnostics = json.loads(stdout)["diagnostics"]
        self.assertIn(expected, [item["code"] for item in diagnostics], diagnostics)

    def tool(self, name):
        path = shutil.which(name)
        if not path:
            self.skipTest(f"{name} is required")
        return path

    def test_freestanding_archive_visibility_and_dual_member_link(self):
        ar = self.tool("llvm-ar")
        readobj = self.tool("llvm-readobj")
        linker = self.tool("wasm-ld")
        producer = self.source("""
fn private_helper(value: i64) -> i64 { return value + 1 }
@export("producer")
fn supply(value: i64) -> i64 { return private_helper(value) }
""", "producer.kova")
        consumer = self.source("""
extern "C" fn producer(value: i64) -> i64
@export("consumer")
fn consume(value: i64) -> i64 { return unsafe { producer(value) } }
""", "consumer.kova")
        target = "--target=wasm32-unknown-unknown"
        for mode in ("standalone", "layered"):
            with self.subTest(mode=mode):
                flag = "--freestanding-archive" if mode == "standalone" else "--freestanding-archive=layered"
                ir, _ = self.run_command(self.compiler, "check", producer, target, flag, "--emit-llvm", "-O0")
                self.assertNotIn("wasm-export-name", ir)
                self.assertRegex(ir, r"define internal [^\n]*@keel_fn_[^\n]*private_helper")
                visibility = "hidden " if mode == "standalone" else ""
                self.assertRegex(ir, rf"define {visibility}i64 @producer\(")
                objects = []
                for source in (producer, consumer):
                    obj = self.work / f"{source.stem}-{mode}.o"
                    self.run_command(self.compiler, "build", source, target, flag, "--emit-obj", "-Oz", "-o", obj)
                    objects.append(obj)
                archive = self.work / f"{mode}.a"
                self.run_command(ar, "rcs", archive, *objects)
                symbols, _ = self.run_command(readobj, "--symbols", archive)
                self.assertRegex(symbols, r"Name: producer\b")
                self.assertRegex(symbols, r"Name: consumer\b")
                self.assertNotRegex(symbols, r"\bEXPORTED\b")
                wasm = self.work / f"{mode}.wasm"
                self.run_command(linker, "--no-entry", "--export=consumer", archive, "-o", wasm)
                self.assertEqual(wasm.read_bytes()[:4], b"\0asm")

        archive = self.work / "driver.a"
        self.run_command(self.compiler, "build", producer, target, "--freestanding-archive", "-o", archive)
        members, _ = self.run_command(ar, "t", archive)
        self.assertEqual(members.splitlines(), ["module.o"])

    def test_no_sanitize_requires_internal_no_suspend_function(self):
        for code in ("@no_suspend\n@no_sanitize\nfn f() {}",
                     "package runtime.kov1433\n@no_sanitize\nfn f() {}",
                     "package runtime_other\n@no_suspend\n@no_sanitize\nfn f() {}"):
            with self.subTest(code=code):
                self.diagnostic(code + "\n", "E0922")

    def test_no_sanitize_emits_disable_attribute(self):
        source = self.source("""
package runtime.kov1433
@no_suspend
@no_sanitize
@export("unsanitized_store")
fn store(data: *mut i64, value: i64) {
    unsafe { ptr_store[i64](data, 0, value) }
}
""")
        for sanitizer in ("address", "thread"):
            with self.subTest(sanitizer=sanitizer):
                ir, _ = self.run_command(
                    self.compiler, "check", source, "--emit-llvm", "-O0", f"--sanitize={sanitizer}",
                )
                self.assertIn("disable_sanitizer_instrumentation noinline", ir)
                body = re.search(r"(?m)^define [^\n]*@keel_fn_[^\n]*store\([^\n]*\n(.*?)^}", ir, re.S)
                self.assertIsNotNone(body, ir)
                self.assertNotRegex(body[1], r"__(?:asan|tsan)_")

    def test_address_sanitizer_reports_kova_out_of_bounds(self):
        self.sanitizer_fault("address", r"""
#include <stdint.h>
#include <stdlib.h>
extern void kova_store(int64_t *, int64_t, int64_t);
int main(void) {
    int64_t *data = malloc(sizeof(*data));
    if (data == NULL) return 2;
    kova_store(data, 1, 17);
    free(data);
    return 0;
}
""", "AddressSanitizer: heap-buffer-overflow")

    def test_thread_sanitizer_reports_kova_data_race(self):
        self.sanitizer_fault("thread", r"""
#include <pthread.h>
#include <stdint.h>
extern void kova_store(int64_t *, int64_t, int64_t);
static int64_t data;
static void *write_thread(void *value) {
    kova_store(&data, 0, (intptr_t)value);
    return NULL;
}
int main(void) {
    pthread_t writer;
    if (pthread_create(&writer, NULL, write_thread, (void *)17)) return 2;
    kova_store(&data, 0, 23);
    return pthread_join(writer, NULL);
}
""", "ThreadSanitizer: data race")

    def sanitizer_fault(self, sanitizer, harness, report):
        clang = os.environ.get("KOVA_TEST_CLANG") or self.tool("clang")
        source = self.source("""
@export("kova_store")
fn store(data: *mut i64, index: i64, value: i64) {
    unsafe { ptr_store[i64](data, index, value) }
}
""")
        driver = self.source(harness, "driver.c")
        for opt in ("-O0", "-O2"):
            with self.subTest(sanitizer=sanitizer, opt=opt):
                obj = self.work / "probe.o"
                executable = self.work / "fault"
                self.run_command(
                    self.compiler, "build", source, "--emit-obj", "--export-only",
                    f"--sanitize={sanitizer}", opt, "-o", obj,
                )
                self.run_command(
                    clang, f"-fsanitize={sanitizer}", "-pthread", driver, obj, "-o", executable,
                )
                env = {**os.environ, "ASAN_OPTIONS": "halt_on_error=1", "TSAN_OPTIONS": "halt_on_error=1"}
                _, stderr = self.run_command(executable, status=None, env=env)
                self.assertIn(report, stderr)


if __name__ == "__main__":
    unittest.main()
