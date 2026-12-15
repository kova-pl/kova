"""KOV-1433 conformance at the Kova CLI and native/Wasm object boundaries."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
THREAD_FLAGS = () if os.name == "nt" else ("-pthread",)

THREAD_DRIVER = r"""
#include <stdint.h>
static void *worker(void *arg);
#ifdef _WIN32
#include <windows.h>
static DWORD WINAPI thread_entry(void *arg) { return worker(arg) != NULL; }
static int run_thread(void *arg) {
    HANDLE thread = CreateThread(NULL, 0, thread_entry, arg, 0, NULL);
    if (!thread) return 1;
    DWORD result;
    int failed = WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0 ||
                 !GetExitCodeThread(thread, &result) || result;
    CloseHandle(thread);
    return failed;
}
#else
#include <pthread.h>
static int run_thread(void *arg) {
    pthread_t thread;
    void *result;
    return pthread_create(&thread, NULL, worker, arg) || pthread_join(thread, &result) || result;
}
#endif
"""


class Kov1433Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-kov1433-")
        self.addCleanup(self.cleanup_directory, directory)
        self.work = Path(directory.name)
        self.compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        build = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build")).resolve()
        self.runtime = build / ("keel_rt.lib" if os.name == "nt" else "libkeel_rt.a")

    def cleanup_directory(self, directory):
        # Windows may briefly retain subprocess handles after a layered build.
        if os.name == "nt":
            for delay in (0.05, 0.1, 0.2, 0.4):
                try:
                    directory.cleanup()
                    return
                except PermissionError:
                    time.sleep(delay)
        directory.cleanup()

    def run_command(self, *args, status=0, env=None, cwd=None, expected_stderr=None):
        # Keep complete output available for IR/JSON assertions and report
        # only the tail when a command fails.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            result = subprocess.run(
                args, cwd=cwd or self.work, env=env, stdout=output, stderr=errors, timeout=120,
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
        if expected_stderr is not None:
            message = None
            if os.name == "nt":
                message = f"returncode={result.returncode} (0x{result.returncode & 0xFFFFFFFF:08X})"
            self.assertIn(expected_stderr, stderr, message)
        return stdout, stderr

    def source(self, code, name="probe.kova"):
        path = self.work / name
        path.write_text(code, encoding="utf-8")
        return path

    def diagnostic(self, code, expected, *options):
        source = self.source(code)
        stdout, _ = self.run_command(self.compiler, "check", "--emit-sema-json", source, *options, status=1)
        diagnostics = json.loads(stdout)["diagnostics"]
        self.assertIn(expected, [item["code"] for item in diagnostics], diagnostics)

    def tool(self, name):
        if name == "wasm-ld":
            override = os.environ.get("KEEL_WASM_LD") or os.environ.get("WASM_LD")
            if override:
                return override
        path = shutil.which(name)
        if not path:
            self.skipTest(f"{name} is required")
        return path

    def run_tls_driver(self, source, driver):
        clang = os.environ.get("KOVA_TEST_CLANG") or self.tool("clang")
        obj = self.work / "tls.o"
        executable = self.work / ("tls.exe" if os.name == "nt" else "tls")
        self.run_command(self.compiler, "build", source, "--emit-obj", "--export-only", "-o", obj)
        self.run_command(clang, *THREAD_FLAGS, driver, obj, self.runtime, "-o", executable)
        return self.run_command(executable)

    def test_native_thread_local_storage_and_lifo_destructors(self):
        source = self.source("""
package runtime.kov1433
@thread_local(dtor: destroy)
let mut first: i64 = 0
@thread_local(dtor: destroy)
let mut second: i64 = 0

@no_suspend
extern "C" fn record_destructor(value: i64)
@no_suspend
fn destroy(value: *mut i64) { unsafe { record_destructor(*value) } }

@no_suspend
@export("exercise_tls")
fn exercise(value: i64, next: i64) -> i64 {
    let address = &first
    let previous = unsafe { *address }
    unsafe { *address = value }
    second = next
    return previous
}
""")
        driver = self.source(THREAD_DRIVER + r"""
extern int64_t exercise_tls(int64_t, int64_t);
static int64_t destroyed[4];
static int count;
void record_destructor(int64_t value) {
    if (count < 4) destroyed[count] = value;
    ++count;
}
static void *worker(void *arg) {
    int64_t value = (intptr_t)arg;
    if (exercise_tls(value - 1, value) || exercise_tls(value, value + 1) != value - 1) return arg;
    return NULL;
}
int main(void) {
    for (intptr_t value = 10; value <= 20; value += 10) {
        if (run_thread((void *)value)) return 1;
    }
    return !(count == 4 && destroyed[0] == 11 && destroyed[1] == 10 &&
             destroyed[2] == 21 && destroyed[3] == 20);
}
""", "driver.c")
        self.run_tls_driver(source, driver)

    def test_native_tls_destructors_span_multiple_chunks(self):
        cells = "".join(
            f"@thread_local(dtor: destroy)\nlet mut cell_{i}: i64 = 0\n"
            for i in range(1, 66)
        )
        stores = "".join(f"    cell_{i} = {i}\n" for i in range(1, 65))
        source = self.source("package runtime.kov1433\n" + cells + """
@no_suspend
extern "C" fn record_destructor(value: i64)
@no_suspend
fn destroy(value: *mut i64) { unsafe { record_destructor(*value) } }

@no_suspend
@export("exercise_tls")
fn exercise() {
""" + stores + """}

@no_suspend
@export("exercise_late_tls")
fn exercise_late() { cell_65 = 65 }
""")
        driver = self.source(THREAD_DRIVER + r"""

extern void exercise_tls(void);
extern void exercise_late_tls(void);
static int64_t destroyed[65];
static unsigned count;

void record_destructor(int64_t value) {
    if (count < 65) destroyed[count] = value;
    ++count;
    if (value == 64 || value == 65) exercise_late_tls();
}

static void *worker(void *arg) {
    (void)arg;
    exercise_tls();
    exercise_tls();
    return NULL;
}

int main(void) {
    if (run_thread(NULL)) return 1;
    if (count != 65 || destroyed[0] != 64 || destroyed[1] != 65) return 2;
    for (unsigned i = 2; i < 65; ++i) {
        if (destroyed[i] != 65 - i) return 3;
    }
    return 0;
}
""", "driver.c")
        self.run_tls_driver(source, driver)

    @unittest.skipUnless(os.name == "posix", "requires POSIX thread exit and signal status")
    def test_tls_teardown_cap_aborts_only_for_fresh_cells(self):
        clang = os.environ.get("KOVA_TEST_CLANG") or self.tool("clang")
        driver = self.source(r"""
#include "kova_pal_tls.h"
#include <pthread.h>
#include <stdbool.h>
#include <stddef.h>

enum { TEARDOWN_LIMIT = 32 };
static int cells[TEARDOWN_LIMIT + 2];
static int destroyed;
static bool overflow;

static void destroy(void *cell) {
    ptrdiff_t index = (int *)cell - cells;
    ++destroyed;
    if (index < TEARDOWN_LIMIT) {
        keel_tls_register(&cells[index + 1], destroy);
    } else if (index == TEARDOWN_LIMIT) {
        keel_tls_register(&cells[0], destroy);
        keel_tls_register(cell, destroy);
        if (overflow) keel_tls_register(&cells[index + 1], destroy);
    }
}

static void *worker(void *arg) {
    (void)arg;
    keel_tls_register(&cells[0], destroy);
    return NULL;
}

int main(int argc, char **argv) {
    (void)argv;
    overflow = argc > 1;
    if (overflow) {
        /* Use process teardown to observe the SIGABRT exit status. */
        keel_tls_register(&cells[0], destroy);
        return 0;
    }
    pthread_t thread;
    if (pthread_create(&thread, NULL, worker, NULL) || pthread_join(thread, NULL)) return 1;
    return destroyed != TEARDOWN_LIMIT + 1;
}
""", "teardown.c")
        native = ROOT / "runtime/native"
        executable = self.work / "teardown"
        self.run_command(clang, "-pthread", "-I", native, driver, native / "kova_pal_tls.c", "-o", executable)
        self.run_command(executable)
        self.run_command(executable, "overflow", status=-signal.SIGABRT)

    @unittest.skipUnless(os.name == "nt", "requires Windows fibers")
    def test_fiber_deletion_does_not_drain_thread_destructors(self):
        clang = os.environ.get("KOVA_TEST_CLANG") or self.tool("clang")
        driver = self.source(r"""
#include <windows.h>
extern void keel_tls_register(void *, void (*)(void *));
static int destroyed, cell;
static void destroy(void *value) { if (value == &cell) ++destroyed; }
static VOID WINAPI fiber(void *caller) {
    keel_tls_register(&cell, destroy);
    SwitchToFiber(caller);
}
static DWORD WINAPI worker(void *unused) {
    (void)unused;
    void *caller = ConvertThreadToFiber(NULL);
    if (!caller) return 1;
    void *child = CreateFiber(0, fiber, caller);
    if (!child) return 2;
    SwitchToFiber(child);
    DeleteFiber(child);
    if (destroyed) return 3;
    return !ConvertFiberToThread();
}
int main(void) {
    HANDLE thread = CreateThread(NULL, 0, worker, NULL, 0, NULL);
    DWORD result;
    if (!thread || WaitForSingleObject(thread, INFINITE) != WAIT_OBJECT_0 ||
        !GetExitCodeThread(thread, &result)) return 4;
    CloseHandle(thread);
    return result || destroyed != 1;
}
""", "fiber.c")
        executable = self.work / "fiber.exe"
        self.run_command(clang, driver, ROOT / "runtime/native/kova_pal_tls.c", "-o", executable)
        self.run_command(executable)

    def test_initial_thread_destructors_run_on_main_return(self):
        source = self.source("""
package runtime.kov1433
@thread_local(dtor: destroy)
let mut first: i64 = 0
@thread_local(dtor: destroy)
let mut second: i64 = 0
@no_suspend
extern "C" fn record_destructor(value: i64)
@no_suspend
fn destroy(value: *mut i64) { unsafe { record_destructor(*value) } }
@no_suspend
@export("exercise_tls")
fn exercise() {
    first = 10
    second = 20
}
""")
        driver = self.source(r"""
#include <stdint.h>
extern void exercise_tls(void);
#ifdef _WIN32
#include <windows.h>
// Process detach can run after the CRT has flushed stdout.
void record_destructor(int64_t value) {
    const char *line = value == 20 ? "20\n" : value == 10 ? "10\n" : "??\n";
    DWORD written;
    WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), line, 3, &written, NULL);
}
#else
#include <stdio.h>
void record_destructor(int64_t value) { printf("%lld\n", (long long)value); }
#endif
int main(void) { exercise_tls(); return 0; }
""", "driver.c")
        stdout, _ = self.run_tls_driver(source, driver)
        self.assertEqual(stdout.splitlines(), ["20", "10"])

    def test_thread_local_target_models(self):
        source = self.source("""
package std.internal.kov1433
@thread_local
let mut cell: i64 = 2 - 2
@export("tls_read")
fn read() -> i64 { return cell }
""")
        base = (self.compiler, "check", source, "--emit-llvm", "-O0")
        for model, flags in (("initialexec", ()), ("localdynamic", ("--shared",))):
            with self.subTest(model=model):
                ir, _ = self.run_command(*base, "--target=x86_64-unknown-linux-gnu", *flags)
                self.assertRegex(ir, rf"internal thread_local\({model}\) global i64 (?:0|zeroinitializer)")
                self.assertRegex(ir, r"call ptr @llvm\.threadlocal\.address\.p0\(")
        ir, _ = self.run_command(*base, "--target=wasm32-unknown-unknown")
        self.assertRegex(ir, r'(?m)^@[^\n]*cell[^\n]* = internal global i64 (?:0|zeroinitializer)')
        self.assertNotIn("llvm.threadlocal.address", ir)

    def test_thread_local_diagnostics(self):
        package = "package runtime.kov1433\n"
        declaration = "@thread_local\nlet mut cell: i64 = 0\n"
        cases = (
            ("package client\n" + declaration, "E0928", ()),
            (package + declaration.replace("let", "pub let"), "E0928", ()),
            (package + '@thread_local\nlet cell: String = ""\n', "E0929", ()),
            (package + "@thread_local\nlet cell: i64 = 1\n", "E0929", ()),
            (package + "fn zero() -> i64 { return 0 }\n@thread_local\nlet cell: i64 = zero()\n", "E0929", ()),
            (package + "@thread_local(dtor: missing)\nlet mut cell: i64 = 0\n", "E0929", ()),
            (package + "@thread_local(dtor: destroy)\nlet mut cell: i64 = 0\n"
             'extern "C" fn keel_coro_yield()\n@no_suspend\n'
             "fn destroy(cell: *mut i64) { unsafe { keel_coro_yield() } }\n", "E0929", ()),
            (package + declaration + "@no_suspend\nfn escape() -> *mut i64 {\n"
             "    let address = &cell\n    return address\n}\n", "E0924", ()),
            (package + declaration + 'extern "C" fn keel_coro_yield()\n'
             "@no_suspend\nfn crosses_suspend() -> i64 {\n"
             "    let address = &cell\n    unsafe { keel_coro_yield() }\n"
             "    return unsafe { *address }\n}\n", "E0924", ()),
            (package + declaration, "E0938", ("--target=wasm64-unknown-unknown",)),
        )
        for code, expected, flags in cases:
            with self.subTest(code=code, expected=expected):
                self.diagnostic(code, expected, *flags)

    def test_freestanding_archive_visibility_and_dual_member_link(self):
        self.assertFalse((ROOT / "runtime/mem/emit_gc_wasm_ir.cmake").exists())
        ar = self.tool("llvm-ar")
        readobj = self.tool("llvm-readobj")
        linker = self.tool("wasm-ld")
        producer = self.source("""
fn private_helper(value: i64) -> i64 { return value ^ 1 }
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
        self.assertEqual([Path(member).name for member in members.splitlines()], ["module.o"])
        self.run_command(linker, "--no-entry", "--export=producer", archive, "-o", self.work / "driver.wasm")

    def test_layered_wasm_l0_transfer_budget(self):
        node = self.tool("node")
        app = self.work / "app"
        shutil.copytree(ROOT / "tests/wasm/fixtures/layered", app)
        output = app / "out"
        self.run_command(
            self.compiler, "build", app, "--release", "--target=wasm32-unknown-unknown",
            "--wasm-chunks=layered", "-o", output, cwd=self.work.parent,
        )
        imports = json.loads((output / "importmap.json").read_text())["imports"]
        assets = [
            output / next(file for name, file in imports.items() if name.startswith(f"keel:{chunk}@"))
            for chunk in ("keel_rt_core", "std_core")
        ]
        compressed, _ = self.run_command(node, "-e", """
const {readFileSync} = require("node:fs");
const {gzipSync} = require("node:zlib");
console.log(process.argv.slice(1).reduce((size, path) => size + gzipSync(readFileSync(path)).length, 0));
""", *assets, cwd=self.work.parent)
        size = int(compressed)
        self.assertLessEqual(size, 8192, f"layered L0 is {size} bytes gzip")

    def test_no_sanitize_requires_internal_no_suspend_function(self):
        for code in ("@no_suspend\n@no_sanitize\nfn f() {}",
                     "package runtime.kov1433\n@no_sanitize\nfn f() {}",
                     "package runtime_other\n@no_suspend\n@no_sanitize\nfn f() {}",
                     'package runtime.kov1433\nextern "C" fn keel_coro_yield()\n'
                     "@no_suspend\n@no_sanitize\nfn f() { unsafe { keel_coro_yield() } }"):
            with self.subTest(code=code):
                self.diagnostic(code + "\n", "E0922")

    def test_no_sanitize_emits_disable_attribute(self):
        source = self.source("""
package runtime.kov1433
@no_suspend
@no_sanitize
@export("unsanitized_store")
fn store(data: *mut i64, value: i64) {
    unsafe { *data = value }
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

    def test_sanitizers_run_on_split_coroutine_resume_and_destroy(self):
        fixture = ROOT / "tests/conformance/coro_dual_entry.kova"
        source = self.source(fixture.read_text(encoding="utf-8").replace("@inline(never)\n", ""))
        for opt in ("-O0", "-O2"):
            for sanitizer, symbol in (("address", "asan"), ("thread", "tsan")):
                with self.subTest(opt=opt, sanitizer=sanitizer):
                    ir, _ = self.run_command(
                        self.compiler, "check", source, "--emit-llvm", "--coro-mode=stackless",
                        opt, f"--sanitize={sanitizer}",
                    )
                    for part in ("resume", "destroy"):
                        body = re.search(
                            rf"(?m)^define [^\n]*@keel_fn_shared\.sl\.{part}\([^\n]*\n(.*?)^}}", ir, re.S,
                        )
                        self.assertIsNotNone(body, f"missing shared coroutine {part} function")
                        self.assertIn(f"__{symbol}_", body[1])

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

    @unittest.skipIf(os.name == "nt", "Clang does not support ThreadSanitizer on Windows MSVC")
    def test_thread_sanitizer_reports_kova_data_race(self):
        self.sanitizer_fault("thread", r"""
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
extern void kova_store(int64_t *, int64_t, int64_t);
static int64_t data;
static atomic_int ready;
static void *write_thread(void *value) {
    atomic_fetch_add_explicit(&ready, 1, memory_order_relaxed);
    while (atomic_load_explicit(&ready, memory_order_relaxed) < 2) {}
    for (int i = 0; i < 32; ++i) kova_store(&data, 0, (intptr_t)value);
    return NULL;
}
int main(void) {
    pthread_t writer;
    if (pthread_create(&writer, NULL, write_thread, (void *)17)) return 2;
    write_thread((void *)23);
    return pthread_join(writer, NULL);
}
""", "ThreadSanitizer: data race")

    def sanitizer_fault(self, sanitizer, harness, report):
        # Sanitizer instrumentation and runtime must use the same LLVM ABI.
        llvm_bin = os.environ.get("KOVA_TEST_LLVM_BIN")
        llvm_clang = Path(llvm_bin) / ("clang.exe" if os.name == "nt" else "clang") if llvm_bin else None
        clang = os.environ.get("KOVA_TEST_CLANG") or (
            str(llvm_clang) if llvm_clang and llvm_clang.is_file() else self.tool("clang")
        )
        source = self.source("""
@export("kova_store")
fn store(data: *mut i64, index: i64, value: i64) {
    let address = builtin.lossy_to[i64](builtin.addr(data))
    unsafe { ptr_store[i64](address, index, value) }
}
""")
        driver = self.source(harness, "driver.c")
        env = {**os.environ, "ASAN_OPTIONS": "halt_on_error=1", "TSAN_OPTIONS": "halt_on_error=1"}
        if os.name == "nt" and sanitizer == "address":
            # The Windows loader needs Clang's ASan DLL even with the static CRT.
            resource, _ = self.run_command(clang, "-print-resource-dir")
            runtime_dir = Path(resource.strip()) / "lib" / "windows"
            dll = "clang_rt.asan_dynamic-x86_64.dll"
            if not (runtime_dir / dll).is_file():
                filename, _ = self.run_command(clang, f"--print-file-name={dll}")
                if Path(filename.strip()).is_file():
                    runtime_dir = Path(filename.strip()).parent
            if (runtime_dir / dll).is_file():
                env["PATH"] = os.pathsep.join((str(runtime_dir), env.get("PATH", "")))
            elif not (runtime_dir / "clang_rt.asan-x86_64.lib").is_file() and not shutil.which(dll):
                self.skipTest(f"{clang} lacks the Windows ASan runtime in {runtime_dir}")
        for opt in ("-O0", "-O2"):
            with self.subTest(sanitizer=sanitizer, opt=opt):
                obj = self.work / "probe.o"
                executable = self.work / ("fault.exe" if os.name == "nt" else "fault")
                self.run_command(
                    self.compiler, "build", source, "--emit-obj", "--export-only",
                    f"--sanitize={sanitizer}", opt, "-o", obj,
                )
                self.run_command(
                    clang, f"-fsanitize={sanitizer}", *THREAD_FLAGS, driver, obj, "-o", executable,
                )
                self.run_command(executable, status=None, env=env, expected_stderr=report)


if __name__ == "__main__":
    unittest.main()
