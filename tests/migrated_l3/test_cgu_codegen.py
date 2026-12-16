"""Black-box migration of tests/test_cgu_codegen.cpp.

Run with the build's public kova and, optionally, its linker response file.
Pass --probe-harness to reuse the build's Stage-1 test executable. The Keel
probe passes raw KIR to Stage-1 and reads the backend timings.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import sysconfig
import tempfile
import time
import unittest
from unittest.mock import patch

from backend_probe import build_probe


WASM_TARGETS = ("wasm32-unknown-unknown", "wasm64-unknown-unknown")

REACTOR_SLEEP_KIR = """\
KIR 2
EXT keel_io_reactor_create i64
EXT keel_io_reactor_destroy void i64
EXT keel_io_reactor_sleep_ns i64 i64 i64 i64
EXT keel_sl_coro_destroy void ptr:void
FN make_reactor i64
RET (call keel_io_reactor_create)
ENDFN
ATTR fn make_reactor export "test_make_reactor"
FN drop_reactor void reactor:i64
EXPR (call keel_io_reactor_destroy (var reactor))
RET
ENDFN
ATTR fn drop_reactor export "test_drop_reactor"
FN destroy_sleep void handle:ptr:void
EXPR (call keel_sl_coro_destroy (var handle))
RET
ENDFN
ATTR fn destroy_sleep export "test_destroy_sleep"
FN sleep i64 reactor:i64 ns:i64 token:i64
RET (call keel_io_reactor_sleep_ns (var reactor) (var ns) (var token))
ENDFN
ATTR fn sleep may_suspend
FN explicit_token i64
RET (call keel_io_reactor_sleep_ns (scalar i64 123) (scalar i64 456) (scalar i64 789))
ENDFN
ATTR fn explicit_token may_suspend
"""


# KIR cannot redeclare the generated keel_sl_fn_sleep poll entry point.
SLEEP_POLL_DRIVER = """\
#include <assert.h>
#include <stdint.h>
#include <unistd.h>

typedef struct { void *handle; int64_t result; } Slot;
extern int64_t test_make_reactor(void);
extern void test_drop_reactor(int64_t);
extern void test_destroy_sleep(void *);
extern int32_t keel_sl_fn_sleep(void *, void *, int64_t, int64_t, int64_t, Slot *);

int main(void) {
    enum { ready = 0, pending = 1, io_closed = 2 };
    const int64_t reactor = test_make_reactor();
    assert(reactor != 0);
    Slot closing = {0}, abandoned = {0}, expiring = {0};
    const int64_t long_sleep = 10000000000LL;
    assert(keel_sl_fn_sleep(NULL, NULL, reactor, long_sleep, 0, &closing) == pending);
    assert(keel_sl_fn_sleep(NULL, NULL, reactor, long_sleep, 0, &closing) == pending);
    assert(keel_sl_fn_sleep(NULL, NULL, reactor, long_sleep, 0, &abandoned) == pending);
    test_destroy_sleep(abandoned.handle);
    int status = keel_sl_fn_sleep(NULL, NULL, reactor, 1000000, 0, &expiring);
    assert(status == pending);
    for (int i = 0; i < 5000 && status == pending; ++i) {
        usleep(1000);
        status = keel_sl_fn_sleep(NULL, NULL, reactor, 1000000, 0, &expiring);
    }
    assert(status == ready && expiring.result == 0);
    test_drop_reactor(reactor);
    assert(keel_sl_fn_sleep(NULL, NULL, reactor, long_sleep, 0, &closing) == ready);
    assert(closing.result == io_closed);
    return 0;
}
"""


MODAL_SOURCE = """\
enum Choice { Value(i64), Empty }
fn query(a: ref Choice, b: ref mut Choice, c: ref frozen Choice, optional: Option[ref Choice]) -> i64 {
    return match a { Choice.Value(n) => n, Choice.Empty => 0 }
}
fn overwrite(value: ref mut Choice, alias: ref mut Choice) -> i64 {
    return match *value {
        Choice.Value(n) => { *alias = Choice.Empty; n },
        Choice.Empty => 0,
    }
}
"""

CLEANUP_SOURCE = """\
struct Resource { id: i64 }
impl Resource { fn destroy(self) { print_i64(self.id) } }
fn release(consume: bool) -> Result[void, i64] {
    let resource = Resource { id: 1 }
    defer resource.destroy()
    errdefer print_i64(2)
    if consume { return Err(3) }
    return Ok(void)
}
fn normal() { errdefer print_i64(9) }
"""

CLEANUP_WORD = "EXT keel_cleanup_push void i64 i32 i64 i64\n"
CLEANUP_TYPED = "EXT keel_cleanup_push void i64 i32 (fnptr:((i64),(i32)):(void)) i64\n"
CLEANUP_CALLBACKS = """\
FN cleanup void context:i64 reason:i32
ENDFN
FN main i64
EXPR (call keel_cleanup_push (int 0) (scalar i32 1) (FN_ADDR (fnptr:((i64),(i32)):(void)) cleanup) (int 0))
EXPR (call keel_cleanup_push (int 0) (scalar i32 3) (int 0) (int 0))
RET (int 0)
ENDFN
"""

SOURCE_LOCATIONS = """\
KIR 2
; ordinary comments are ignored
; @file 0 "alpha.kova"
; @note ignored
; @loc 0 3 5
FN main i64
; @loc 0 7 9
LET x i64 (int 41)
; @loc 0 8 3
EXPR (call print_i64 (bin + (var x) (int 1)))
RET (int 0)
ENDFN
"""

HOST_ENTRIES = """\
KIR 2
FN stage1_analyze_snapshot str entry:str overlay:i64 lints:i64
RET (var entry)
ENDFN
FN stage1_analyzer_available i64
RET (int 1)
ENDFN
FN stage1_format_source str source:str path:str
RET (var source)
ENDFN
FN main i64
RET (int 0)
ENDFN
"""

MISMATCHED_HOST_ENTRIES = """\
KIR 2
FN stage1_analyze_snapshot str entry:str overlay:u64 lints:i64
RET (var entry)
ENDFN
FN stage1_format_source void
ENDFN
FN main i64
RET (int 0)
ENDFN
"""

TRAIT_DISPATCH = """\
KIR 2
STRUCT Widget n:i64
TRAIT Hidden get()->i64
TRAIT Published get()->i64
ATTR trait Hidden private
ATTR trait Published public
VTABLE widget_hidden Hidden Widget get
VTABLE widget_pub Published Widget get
FN get i64 self:heap:Widget
RET (int 42)
ENDFN
FN private_call i64 value:dyn:Hidden
RET (dyn_call Hidden 0 i64 (var value))
ENDFN
FN public_call i64 value:dyn:Published
RET (dyn_call Published 0 i64 (var value))
ENDFN
FN marker i64
RET (int 0)
ENDFN
ATTR fn marker export "open_world_marker"
"""


def synthetic_kir(mutate=False, *, helpers=200, steps=50):
    lines = ["KIR 2"]
    for function in range(helpers):
        lines.append(f"FN helper_{function} i64 x:i64")
        for step in range(steps):
            operand = "x" if step == 0 else f"v{step - 1}"
            value = step + 1
            if mutate and function == 97 and step == 0:
                value += 1
            lines.append(f"LET v{step} i64 (bin + (var {operand}) (int {value}))")
        if function + 1 < helpers:
            lines.append(f"RET (call helper_{function + 1} (var v{steps - 1}))")
        else:
            lines.append(f"RET (var v{steps - 1})")
        lines.append("ENDFN")
    lines.extend([
        "FN main i64",
        "LET result i64 (call helper_0 (int 1))",
        "EXPR (call print_i64 (var result))",
        "RET (int 0)",
        "ENDFN",
    ])
    return "\n".join(lines) + "\n"


def located_kir(path, shift_line=False):
    lines = ["KIR 2", f'; @file 0 "{path}"']
    for function in range(64):
        line = 1000 + function * 10
        statement = line + (5 if shift_line and function == 7 else 2)
        lines.extend([
            f"; @loc 0 {line} 1",
            f"FN helper_{function} i64 x:i64",
            f"; @loc 0 {statement} 2",
            f"LET v i64 (bin + (var x) (int {function + 1}))",
        ])
        if function < 63:
            lines.append(f"RET (call helper_{function + 1} (var v))")
        else:
            lines.append("RET (var v)")
        lines.append("ENDFN")
    lines.extend(["FN main i64", "RET (call helper_0 (int 1))", "ENDFN"])
    return "\n".join(lines) + "\n"


def context_kir(main_type, leaf_type):
    return f"""\
KIR 2
FN main i64
EXPR (ctx_get 917 {main_type})
RET (call context_leaf)
ENDFN
FN context_leaf i64
EXPR (ctx_get 917 {leaf_type})
RET (int 0)
ENDFN
"""


def invoke(*args, cwd, env, timeout=120, combined=False):
    return subprocess.run(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combined else subprocess.PIPE, timeout=timeout,
    )


def transcript(result):
    return (
        f"{result.args} exited {result.returncode}\n"
        f"{result.stdout.decode(errors='replace')}"
        f"{(result.stderr or b'').decode(errors='replace')}"
    )


def resolve_cmake_build_dir(compiler, backend_rsp):
    for directory in (backend_rsp.parent, compiler.parent, compiler.parent.parent):
        if (directory / "CMakeCache.txt").is_file():
            return directory
    return backend_rsp.parent


def elf_is_static(path):
    """A static ELF64 executable has no PT_INTERP program header."""
    with path.open("rb") as binary:
        header = binary.read(64)
        if len(header) != 64 or header[:5] != b"\x7fELF\x02" or header[5] not in (1, 2):
            return False
        endian = "<" if header[5] == 1 else ">"
        offset, = struct.unpack_from(endian + "Q", header, 32)
        stride, count = struct.unpack_from(endian + "HH", header, 54)
        if offset < 64 or stride < 56 or not count or offset + stride * count > path.stat().st_size:
            return False
        for index in range(count):
            binary.seek(offset + index * stride)
            if struct.unpack(endian + "I", binary.read(4))[0] == 3:
                return False
        return True


def musl_poll_toolchain(build_dir, backend_rsp, compiler=None):
    if not sys.platform.startswith("linux"):
        return None
    if "musl" in (sysconfig.get_config_var("HOST_GNU_TYPE") or ""):
        return None
    cmake_dir = resolve_cmake_build_dir(compiler, backend_rsp) if compiler else build_dir
    cache = cmake_dir / "CMakeCache.txt"
    settings = {}
    if cache.is_file():
        for line in cache.read_text(encoding="utf-8").splitlines():
            if line.startswith(("KOVA_STATIC_TOOLCHAIN:", "KOVA_STATIC_DIST:",
                                "KOVA_MUSL_SYSROOT:", "CMAKE_C_COMPILER:")):
                key, value = line.split("=", 1)
                settings[key.split(":")[0]] = value
    # KOVA_STATIC_DIST enables the toolchain without updating its cached BOOL.
    enabled = ("ON", "YES", "TRUE", "1")
    is_musl = any(settings.get(key, "").upper() in enabled
                  for key in ("KOVA_STATIC_TOOLCHAIN", "KOVA_STATIC_DIST"))
    if not (is_musl or "musl" in backend_rsp.read_text().lower() or
            (compiler and elf_is_static(compiler))):
        return None
    # Never load musl pthread storage into glibc (40 vs 48 byte mutexes on ARM64).
    # Fail closed if a relocated static build lacks its native toolchain.
    if not settings.get("KOVA_MUSL_SYSROOT") or not settings.get("CMAKE_C_COMPILER"):
        raise RuntimeError("musl sleep poll requires the build's C compiler and musl sysroot")
    return settings["CMAKE_C_COMPILER"], Path(settings["KOVA_MUSL_SYSROOT"])


class MuslPollToolchainTests(unittest.TestCase):
    def test_static_dist_overrides_cached_toolchain_off(self):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            (build / "CMakeCache.txt").write_text(
                "KOVA_STATIC_DIST:BOOL=ON\nKOVA_STATIC_TOOLCHAIN:BOOL=OFF\n"
                "KOVA_MUSL_SYSROOT:PATH=/sysroot\nCMAKE_C_COMPILER:FILEPATH=/bin/clang\n",
                encoding="utf-8",
            )
            rsp = build / "keel_backend_libs.rsp"
            rsp.write_text("-lm", encoding="utf-8")
            with patch.object(sys, "platform", "linux"), patch.object(
                sysconfig, "get_config_var", return_value="aarch64-linux-gnu"
            ):
                self.assertEqual(musl_poll_toolchain(build, rsp), ("/bin/clang", Path("/sysroot")))

    @patch.object(sys, "platform", "linux")
    @patch.object(sysconfig, "get_config_var", return_value="aarch64-linux-gnu")
    def test_self_hosted_compiler_uses_backend_cache(self, _host):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            compiler = build / "self-hosted-bin/kova"
            compiler.parent.mkdir()
            rsp = build / "keel_backend_libs.rsp"
            sysroot = Path("/tmp/kova-toolchain-sdk-linux-aarch64/sysroot")
            rsp.write_text(f"--sysroot={sysroot}")
            (build / "CMakeCache.txt").write_text(
                "KOVA_STATIC_TOOLCHAIN:BOOL=ON\nCMAKE_C_COMPILER:FILEPATH=/bin/clang\n"
                f"KOVA_MUSL_SYSROOT:PATH={sysroot}\n"
            )
            self.assertEqual(resolve_cmake_build_dir(compiler, rsp), build)
            self.assertEqual(musl_poll_toolchain(compiler.parent, rsp, compiler), ("/bin/clang", sysroot))

    @patch.object(sys, "platform", "linux")
    @patch.object(sysconfig, "get_config_var", return_value="aarch64-linux-gnu")
    def test_static_indicators_require_native_toolchain_even_with_cached_off(self, _host):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            (build / "CMakeCache.txt").write_text("KOVA_STATIC_TOOLCHAIN:BOOL=OFF\n")
            rsp = build / "keel_backend_libs.rsp"
            rsp.write_text("-lm")
            compiler = build / "kova"
            elf = bytearray(64 + 2 * 56)
            elf[:6] = b"\x7fELF\x02\x01"
            struct.pack_into("<Q", elf, 32, 64)
            struct.pack_into("<HH", elf, 54, 56, 2)
            struct.pack_into("<I", elf, 64, 1)
            compiler.write_bytes(elf)
            with self.assertRaisesRegex(RuntimeError, "musl sysroot"):
                musl_poll_toolchain(build, rsp, compiler)
            struct.pack_into("<I", elf, 64 + 56, 3)
            compiler.write_bytes(elf)
            self.assertIsNone(musl_poll_toolchain(build, rsp, compiler))
            rsp.write_text("--target=aarch64-linux-musl")
            with self.assertRaisesRegex(RuntimeError, "musl sysroot"):
                musl_poll_toolchain(build, rsp, compiler)


def llvm_assembler(build_dir):
    # CMake can find Homebrew LLVM even when its tools are off PATH.
    cache = build_dir / "CMakeCache.txt"
    if cache.is_file():
        for line in cache.read_text(encoding="utf-8").splitlines():
            if line.startswith("LLVM_DIR:"):
                llvm_dir = Path(line.split("=", 1)[1]).resolve()
                name = "llvm-as.exe" if sys.platform == "win32" else "llvm-as"
                executable = llvm_dir / "../../../bin" / name
                if executable.is_file():
                    return executable.resolve()
    return shutil.which("llvm-as")


class CguCodegenTests(unittest.TestCase):
    @classmethod
    def prepare(cls, directory, probe_harness):
        cls.suite = Path(directory).resolve()
        cls.env = dict(os.environ)
        for name in ("KOVA_LLVM_BRIDGE_WORKER_EXE", "KEEL_BRIDGE_WORKER_NO_CACHE",
                     "KEEL_CGU_COUNT", "KEEL_CGU_JOBS", "KEEL_CORO_MODE",
                     "KEEL_SANITIZE_MEM", "KEEL_TEST_CGU_COMPILER_DIGEST"):
            cls.env.pop(name, None)
        cls.env.update(
            KEEL_BACKEND_RSP=str(cls.backend_rsp),
            KEEL_CACHE_DIR=str(cls.suite / "cache"),
            KEEL_CGU_CACHE="1",
            KEEL_FRONTEND_CACHE="0",
            KEEL_GLOBAL_CACHE_DIR=str(cls.suite / "global-cache"),
            TMPDIR=str(cls.suite),
            TMP=str(cls.suite),
            TEMP=str(cls.suite),
        )
        if probe_harness is not None:
            cls.probe = (probe_harness, "cgu-codegen")
        else:
            source = Path(__file__).with_name("cgu_codegen_probe.kova").read_text(encoding="utf-8")
            source += "\nfn main() -> i64 { return cgu_probe_main(1) }\n"
            # Use one CGU for the standalone probe build. The cases use their own CGU settings.
            env = dict(cls.env, KEEL_CGU_COUNT="1")
            cls.probe = (build_probe(cls.compiler, cls.suite, source, env=env),)
        # Fingerprint the test executable once without hashing it in the unoptimized harness.
        digest = hashlib.sha256()
        with cls.probe[0].open("rb") as executable:
            for chunk in iter(lambda: executable.read(1024 * 1024), b""):
                digest.update(chunk)
        cls.env["KEEL_TEST_CGU_COMPILER_DIGEST"] = digest.hexdigest()

    def setUp(self):
        self.work = self.suite / self._testMethodName
        self.work.mkdir()
        self.env = dict(
            type(self).env, KEEL_GLOBAL_CACHE_DIR=str(self.work / "global-cache"),
            KEEL_CACHE_DIR=str(self.work / "cache"),
            TMPDIR=str(self.work), TMP=str(self.work), TEMP=str(self.work),
        )

    def command(self, *args, status=0, cgu_count=None, combined=False):
        env = self.env
        if cgu_count is not None:
            env = dict(env, KEEL_CGU_COUNT=str(cgu_count))
        result = invoke(*args, cwd=self.work, env=env, combined=combined)
        self.assertEqual(result.returncode, status, transcript(result))
        return result

    def write(self, name, source):
        path = self.work / name
        path.write_text(source, encoding="utf-8")
        return path

    def inspect(self, kir, target="", *, optimized=False, diagnostic=None):
        path = self.write("inspect.kir", kir)
        mode = "inspect-opt" if optimized else "inspect"
        result = self.command(*self.probe, mode, path, target, "",
                              status=2 if diagnostic else 0)
        if diagnostic:
            self.assertIn("kir deserialize error:", result.stderr.decode(), transcript(result))
            self.assertIn(diagnostic, result.stderr.decode(), transcript(result))
        else:
            self.verify_llvm(result.stdout)
        return result.stdout.decode().replace("\r\n", "\n")

    def verify_llvm(self, llvm):
        path = self.work / "emitted.ll"
        path.write_bytes(llvm)
        self.command(self.assembler, "--disable-output", path)

    def source_llvm(self, path):
        result = self.command(self.compiler, "check", path, "--emit-llvm", "--opt=0")
        self.verify_llvm(result.stdout)
        return result.stdout.decode().replace("\r\n", "\n")

    def build(self, kir, name, *, mode="native", extra="", cgu_count=None, status=0):
        path = self.write("link.kir", kir)
        suffix = ".exe" if sys.platform == "win32" and mode in ("native", "debug", "release") else ""
        output = self.work / (name + suffix)
        result = self.command(*self.probe, mode, path, output, extra, status=status, cgu_count=cgu_count)
        if status == 0:
            self.assertTrue(output.is_file(), transcript(result))
        return output, json.loads(result.stdout), result.stderr.decode()

    def run_binary(self, output):
        result = self.command(output, combined=True)
        return result.returncode, result.stdout.replace(b"\r\n", b"\n")

    def all_misses(self, stats, minimum):
        self.assertGreaterEqual(stats["cgu_total"], minimum, stats)
        self.assertEqual((stats["cgu_hits"], stats["cgu_misses"]), (0, stats["cgu_total"]), stats)

    def all_hits(self, stats, total):
        self.assertEqual((stats["cgu_total"], stats["cgu_hits"], stats["cgu_misses"]),
                         (total, total, 0), stats)

    def one_miss(self, stats, total):
        self.assertEqual((stats["cgu_total"], stats["cgu_hits"], stats["cgu_misses"]),
                         (total, total - 1, 1), stats)

    def test_modal_reference_llvm(self):
        path = self.write("modal.kova", MODAL_SOURCE)
        self.command(self.compiler, "check", path, "--syntax-only")
        self.command(self.compiler, "check", path)
        llvm = self.source_llvm(path)
        self.assertRegex(
            llvm, r"@keel_fn_query\(ptr nonnull %a(?:\.\d+)?, ptr nonnull %b(?:\.\d+)?, "
                  r"ptr nonnull %c(?:\.\d+)?, ptr %optional(?:\.\d+)?\)",
        )
        self.assertRegex(llvm, r"load ptr, [^\n]*!nonnull")
        self.assertNotIn("RefCell", llvm)
        self.assertNotIn("keel_chunk_mgr_validate", llvm)
        self.assertRegex(llvm, r"extractvalue %enum\.Choice [^\n]+, 0")
        # Stack slot reuse can give a snapshot a shared byte-array allocation.
        snapshots = re.findall(
            r"getelementptr [^\n]+%enum\.Choice, ptr (%(?:match\.snapshot|aggregate\.storage)\d*), i32 0, i32 1\b",
            llvm,
        )
        self.assertTrue(snapshots, "expected a payload read from an enum snapshot")
        for slot in sorted(set(snapshots)):
            slot = re.escape(slot)
            self.assertRegex(llvm, rf"{slot} = alloca (?:%enum\.Choice|\[\d+ x i8\]),")
            self.assertRegex(llvm, rf"store %enum\.Choice [^\n]+, ptr {slot},")

    def test_cleanup_llvm(self):
        path = self.write("cleanup.kova", CLEANUP_SOURCE)
        self.command(self.compiler, "check", path)
        llvm = self.source_llvm(path)
        self.assertRegex(llvm, r'alloca (?:\{ ptr, ptr, ptr, i32, i32 \}|%"struct\.\$stack\.words\.5")')
        for marker in (
            "call void @keel_cleanup_push",
            "call void @keel_cleanup_unwind_to",
        ):
            self.assertIn(marker, llvm)
        self.assertRegex(llvm, r"call (?:zeroext )?i1 @keel_task_is_cancelled\(")
        thunks = re.findall(r'^define void @"[^"]*\.cleanup\.[^"]+"\([^\n]*\) #(\d+)',
                            llvm, flags=re.MULTILINE)
        self.assertTrue(thunks, "expected cleanup thunks")
        for group in set(thunks):
            self.assertRegex(llvm, rf"attributes #{group} = {{[^}}]*\bnounwind\b")
        self.assertNotIn("landingpad", llvm)
        self.assertNotIn("@malloc(", llvm)

    def test_cleanup_kir_compatibility(self):
        for declarations in (CLEANUP_WORD + CLEANUP_TYPED, CLEANUP_TYPED + CLEANUP_WORD):
            with self.subTest(declarations=declarations):
                llvm = self.inspect("KIR 2\n" + declarations + CLEANUP_CALLBACKS)
                self.assertIn("declare void @keel_cleanup_push(i64, i32, i64, i64)", llvm)
                self.assertIn("ptrtoint (ptr @keel_fn_cleanup to i64)", llvm)

        for body, diagnostic in (
            (CLEANUP_WORD + CLEANUP_WORD, "duplicate function"),
            (CLEANUP_WORD + CLEANUP_TYPED.replace("((i64),(i32))", "((i32),(i32))"), "duplicate function"),
            (CLEANUP_TYPED + CLEANUP_CALLBACKS, "expected"),
        ):
            with self.subTest(body=body):
                self.inspect("KIR 2\n" + body, diagnostic=diagnostic)

    def test_kir_source_locations(self):
        llvm = self.inspect(SOURCE_LOCATIONS)
        (file_id,) = re.findall(r'!(\d+) = !DIFile\(filename: "alpha\.kova"', llvm)
        (scope,) = re.findall(rf'!(\d+) = distinct !DISubprogram\(name: "main", [^\n]*file: !{file_id}, line: 3,', llvm)
        locations = re.findall(rf'!DILocation\(line: (\d+), column: (\d+), scope: !{scope}\)', llvm)
        statements = {(line, column) for line, column in locations if line != "3"}
        self.assertEqual(statements, {("7", "9"), ("8", "3")}, locations)
        # Without statement markers the emitted instructions inherit the
        # declaration location, including its column.
        declaration_only = SOURCE_LOCATIONS.replace("; @loc 0 7 9\n", "").replace("; @loc 0 8 3\n", "")
        self.assertIn("!DILocation(line: 3, column: 5,", self.inspect(declaration_only))
        output, _, _ = self.build(SOURCE_LOCATIONS, "loc-exec")
        self.assertEqual(self.run_binary(output), (0, b"42\n"))

    def test_host_entry_symbols(self):
        nm = shutil.which("llvm-nm") or shutil.which("nm")
        if nm is None:
            self.skipTest("Object symbol inspection requires llvm-nm or nm")
        analyzer = "keel_fn_stage1_analyze_snapshot"
        probe = "keel_fn_stage1_analyzer_available"
        formatter = "keel_fn_stage1_format_source"
        if sys.platform == "win32":
            mismatched_expected = {"keel_fn_main", "main"}
            mismatched_absent = {analyzer, formatter, analyzer + ".value", formatter + ".value"}
        else:
            mismatched_expected = {analyzer, formatter}
            mismatched_absent = {analyzer + ".value", formatter + ".value"}
        llvm = self.inspect(MISMATCHED_HOST_ENTRIES)
        for name in ("stage1_analyze_snapshot", "stage1_format_source"):
            self.assertRegex(llvm, rf'define [^\n]+ @(?:"keel_fn_{name}"|keel_fn_{name})\(')
            self.assertNotIn(f'@keel_fn_{name}.value', llvm)
        for name, kir, expected, absent in (
            ("host-entry", HOST_ENTRIES,
             {analyzer, probe, formatter, analyzer + ".value", formatter + ".value"}, set()),
            ("host-entry-mismatched", MISMATCHED_HOST_ENTRIES,
             mismatched_expected, mismatched_absent),
        ):
            with self.subTest(name=name):
                obj = self.work / (name + ".o")
                self.build(kir, name, mode="release", extra=obj)
                defined_only = "-U" if sys.platform == "darwin" else "--defined-only"
                symbols = self.command(nm, "-g", defined_only, obj).stdout.decode()
                names = {line.split()[-1].lstrip("_") for line in symbols.splitlines() if line.split()}
                self.assertTrue(expected <= names, (expected - names, symbols))
                self.assertFalse(absent & names, symbols)

    def test_coff_release_executable_linkage(self):
        kir = HOST_ENTRIES + """\
EXT unresolved_optional_runtime_feature void
FN unused_optional_feature void
EXPR (call unresolved_optional_runtime_feature)
ENDFN
FN exported i64
RET (int 42)
ENDFN
ATTR fn exported export "coff_public_function"
FN stage1_format_available i64
RET (int 1)
ENDFN
FN keel_vthread_entry void entry:i64 arg:i64
ENDFN
"""
        path = self.write("coff-release.kir", kir)
        # Release LLVM builds may have only the host architecture enabled.
        arch = "aarch64" if platform.machine().lower() in {"arm64", "aarch64"} else "x86_64"
        result = self.command(*self.probe, "inspect-coff-executable", path,
                              f"{arch}-pc-windows-msvc", self.work / "coff-release.o")
        self.verify_llvm(result.stdout)
        ir = result.stdout.decode()
        self.assertIn('define internal void @"keel_fn_unused_optional_feature"(', ir)
        self.assertIn('call void @"unresolved_optional_runtime_feature"(', ir)
        self.assertIn('define i32 @main(', ir)
        self.assertIn('define i64 @"keel_fn_main"(', ir)
        self.assertIn('define i64 @"keel_fn_exported"(', ir)
        self.assertIn('define dllexport i64 @"coff_public_function"(', ir)
        for name in ("stage1_analyze_snapshot", "stage1_format_source"):
            self.assertIn(f'define %keel.text @"keel_fn_{name}.value"(', ir)
            self.assertIn(f'define dllexport ptr @"keel_fn_{name}"(', ir)
        for name, return_type in (("stage1_analyzer_available", "i64"),
                                  ("stage1_format_available", "i64"), ("keel_vthread_entry", "void")):
            self.assertIn(f'define {return_type} @"keel_fn_{name}"(', ir)

    @unittest.skipUnless(sys.platform == "win32", "requires a native COFF link")
    def test_coff_release_kept_object_links_without_optional_extern(self):
        source = self.write("optional.kova", """\
extern "C" fn unresolved_optional_runtime_feature() -> i64
fn unused_optional_feature() -> i64 { return unsafe { unresolved_optional_runtime_feature() } }
fn main() -> i64 { return 0 }
""")
        for optimization in ("-O2", "--release"):
            with self.subTest(optimization=optimization):
                obj = self.work / f"optional{optimization}.o"
                output = self.work / f"optional{optimization}.exe"
                self.command(self.compiler, "build", source, optimization, "--keep-obj", obj, "-o", output)
                self.assertNotIn(b"unresolved_optional_runtime_feature", obj.read_bytes())
                self.assertEqual(self.run_binary(output), (0, b""))

    def test_cgu_locations_key(self):
        base = "/tmp/workspace-a/src/module.kova"
        moved = "/tmp/workspace-b/src/module.kova"
        _, cold, _ = self.build(located_kir(base), "located-base", mode="debug")
        self.all_misses(cold, 2)
        _, relocated, _ = self.build(located_kir(moved), "located-relocated", mode="debug")
        # Raw external paths have distinct /keel-ext/<digest> debug identities.
        # Only the CGU carrying those locations must miss; the location-free
        # entry remains reusable. Repeating the same identity is a full hit.
        self.one_miss(relocated, cold["cgu_total"])
        _, repeated, _ = self.build(located_kir(moved), "located-repeated", mode="debug")
        self.all_hits(repeated, cold["cgu_total"])
        _, shifted, _ = self.build(located_kir(base, shift_line=True), "located-shifted", mode="debug")
        self.one_miss(shifted, cold["cgu_total"])

    def test_cgu_context_slot_types(self):
        conflict = context_kir("bool", "i64")
        for stage, warm_type in (("cold", "i64"), ("partial", "bool"), ("all-hit", None)):
            with self.subTest(cache=stage):
                output, _, error = self.build(conflict, stage, cgu_count=2, status=2)
                self.assertIn("kir deserialize error:", error)
                self.assertIn("expected bool, got i64", error)
                self.assertFalse(output.exists())
                if warm_type is not None:
                    _, warmup, _ = self.build(
                        context_kir(warm_type, warm_type), "valid-" + warm_type, cgu_count=2,
                    )
                    self.all_misses(warmup, 2)

    def test_wasm_cgu_cache(self):
        kir = "KIR 2\nFN main i64\nRET (call part0)\nENDFN\n" + "".join(
            f"FN part{i} i64\nRET (int 42)\nENDFN\n" for i in range(16)
        )
        _, native, _ = self.build(kir, "target-native", cgu_count=2)
        self.all_misses(native, 2)
        total = native["cgu_total"]
        for target in WASM_TARGETS:
            with self.subTest(target=target):
                output, cold, _ = self.build(kir, target + ".wasm", mode="wasm", extra=target)
                self.all_misses(cold, total)
                self.assertEqual(cold["cgu_total"], total, cold)
                output.unlink()
                output, warm, _ = self.build(kir, target + ".wasm", mode="wasm", extra=target)
                self.all_hits(warm, total)
                self.assertEqual(output.read_bytes()[:4], b"\0asm")

    def test_semantic_ids(self):
        def signed(value):
            return int.from_bytes(value.to_bytes(8, "big"), "big", signed=True)

        def identity(fingerprint, name):
            value, digest = self.command(*self.probe, "identity", fingerprint, name).stdout.decode().splitlines()
            return int(value), digest

        widget = 'STRUCT widget.Item value:i64\nATTR struct widget.Item package_fingerprint "widget-fp"\n'
        spare = "STRUCT spare.Other value:i32\n"
        first = self.inspect(
            'KIR 2\nPACKAGE "caller"\n' + widget + spare + """
CTX_SLOT first "widget-fp" "widget.slot"
CTX_KEY first i64
FN value i64
RET (CTX_ID first)
ENDFN
""", WASM_TARGETS[0])
        second = self.inspect(
            'KIR 2\nPACKAGE "callee"\n' + spare + widget + """
FN value i64
RET (CTX_ID other)
ENDFN
CTX_KEY other i64
CTX_SLOT other "widget-fp" "widget.slot"
""", WASM_TARGETS[0])
        type_id, digest = identity("widget-fp", "widget.Item")
        self.assertEqual(type_id, int(digest[:16], 16))
        self.assertGreater(type_id, 2**32 - 1)
        other_id, _ = identity("other-fp", "widget.Item")
        self.assertNotEqual(type_id, other_id)
        slot_id, _ = identity("widget-fp", "widget.slot")
        for llvm in (first, second):
            self.assertIn(f"i64 8, i64 8, i64 {signed(type_id)}", llvm)
            self.assertIn(f"ret i64 {signed(slot_id)}", llvm)

    def test_open_world_dispatch(self):
        # The export opens the world for the inspection ABI, which emits a
        # module rather than returning the chunk analysis summary.
        for kir, private_is_direct in (
            (TRAIT_DISPATCH, True),
            (TRAIT_DISPATCH.replace("ATTR trait Hidden private\n", ""), False),
        ):
            with self.subTest(private_trait=private_is_direct):
                llvm = self.inspect(kir, optimized=True)
                for name, is_direct in (("private_call", private_is_direct), ("public_call", False)):
                    (body,) = re.findall(rf"^define [^\n]*@keel_fn_{name}\([^\n]*\n(.*?)^}}",
                                         llvm, flags=re.MULTILINE | re.DOTALL)
                    if is_direct:
                        self.assertIn("ret i64 42", body)
                        self.assertNotRegex(body, r"\bcall\b")
                    else:
                        self.assertRegex(body, r"\bcall i64 %")

    def test_parallel_cache_and_execution(self):
        original = synthetic_kir()
        mutated = synthetic_kir(mutate=True)
        single_exe, single, _ = self.build(original, "single", extra=self.work / "single.o")
        self.assertEqual(single["cgu_total"], 0, single)
        single_run = self.run_binary(single_exe)
        self.assertTrue(single_run[1], single_run)

        sharded_exe, cold, _ = self.build(original, "sharded")
        self.all_misses(cold, 4)
        self.assertEqual(self.run_binary(sharded_exe), single_run)

        _, warm, _ = self.build(original, "sharded")
        total = cold["cgu_total"]
        self.all_hits(warm, total)
        relocated = original.replace("KIR 2\n", 'KIR 2\n; @file 0 "/tmp/other-workspace/src/module.kova"\n', 1)
        _, moved, _ = self.build(relocated, "relocated")
        self.all_hits(moved, total)

        changed_exe, changed, _ = self.build(mutated, "mutated")
        changed_single, _, _ = self.build(mutated, "mutated-single", extra=self.work / "mutated-single.o")
        self.one_miss(changed, total)
        if sys.platform == "win32" or os.environ.get("GITHUB_ACTIONS") == "true":
            # Worker startup and shared runner contention affect wall time.
            # A one-shard edit must still beat a cold build of this fixture.
            self.assertLess(changed["llvm_codegen_us"], cold["llvm_codegen_us"], (changed, cold))
        else:
            self.assertLessEqual(changed["llvm_codegen_us"], 180_000, changed)
        changed_run = self.run_binary(changed_exe)
        self.assertEqual(changed_run, self.run_binary(changed_single))
        self.assertNotEqual(changed_run[1], single_run[1])

    def test_sharded_shared_library(self):
        library, stats, _ = self.build(synthetic_kir(), "sharded_lib", mode="shared", cgu_count=4)
        self.assertGreaterEqual(stats["cgu_total"], 2, stats)
        if sys.platform == "darwin":
            symbols = self.command("nm", "-gU", library).stdout.decode()
            self.assertNotIn("_main", {line.split()[-1] for line in symbols.splitlines() if line.split()})
            self.assertNotIn("_keel_fn_", symbols)
        elif sys.platform != "win32":
            symbols = self.command("nm", "-D", "--defined-only", library).stdout.decode()
            self.assertNotIn("main", {line.split()[-1] for line in symbols.splitlines() if line.split()})
            self.assertNotIn("keel_fn_", symbols)

    def test_default_debug_cache(self):
        kir = synthetic_kir()
        _, cold, _ = self.build(kir, "debug-default", mode="debug")
        self.all_misses(cold, 4)
        executable, warm, _ = self.build(kir, "debug-default", mode="debug")
        self.all_hits(warm, cold["cgu_total"])
        if sys.platform == "darwin":
            debug_map = self.command("nm", "-ap", executable).stdout.decode()
            objects = [Path(line.split(" OSO ", 1)[1].strip())
                       for line in debug_map.splitlines() if " OSO " in line]
            self.assertGreaterEqual(len(objects), 2, debug_map)
            for obj in objects:
                # ld records static archive members as archive.a(member.o).
                archive = re.fullmatch(r"(.+\.a)\([^()]+\)", str(obj))
                path = self.work / (archive[1] if archive else obj)
                self.assertTrue(path.is_file(), obj)

    def test_retained_self_link_archive_uses_the_cgu_cache(self):
        self.env.update(KEEL_KEEP_SELF_LINK_ARCHIVE="1", KEEL_CACHE_DIR="",
                        KEEL_FRONTEND_CACHE="1", KOVA_CACHE_STATS="1", KEEL_CGU_COUNT="2")
        helper = Path(__file__).resolve().parents[2] / "scripts/ci_cache_helper.py"
        helpers = "".join(f"pub fn helper{i}() -> i64 {{ return {i} }}\n" for i in range(8))
        program = "import helpers\nfn main() -> i64 { print_i64(helper7()); return 0 }\n"
        exe = "retained.exe" if sys.platform == "win32" else "retained"
        hashes = []
        for checkout, expected_hits, answer in (("cold", 0, 7), ("relocated", 2, 7), ("edited", 1, 17)):
            directory = self.work / checkout
            sources = directory / "stage1"
            sources.mkdir(parents=True)
            source = sources / "retained.kova"
            source.write_text(program, encoding="utf-8")
            (sources / "helpers.kova").write_text(
                helpers.replace("return 7 }", f"return {answer} }}"), encoding="utf-8",
            )
            build_dir = directory / "build"
            build_dir.mkdir()
            output = build_dir / exe
            archive = build_dir / "retained.a"
            result = invoke(sys.executable, helper, "cache-stats", "--action", "compile",
                            "--artifact", "retained", "--", self.compiler, "build", source,
                            "--opt=0", "--self-link", f"--keep-obj={archive}", "-o", output,
                            cwd=directory, env=self.env)
            self.assertEqual(result.returncode, 0, transcript(result))
            line, = result.stdout.decode().splitlines()
            self.assertTrue(line.startswith("KOVA_CACHE_STATS "), line)
            stats = json.loads(line.partition(" ")[2])
            self.assertEqual(stats["cache_root"], self.env["KEEL_GLOBAL_CACHE_DIR"])
            self.assertEqual((stats["cgu_reused"], stats["cgu_emitted"]), (expected_hits, 2 - expected_hits), stats)
            self.assertGreater(stats["link_ms"], 0, stats)
            with archive.open("rb") as stream:
                self.assertEqual(stream.read(8), b"!<arch>\n")
            hashes.append(hashlib.sha256(archive.read_bytes()).hexdigest())
            self.assertEqual(self.run_binary(output), (0, f"{answer}\n".encode()))
        self.assertEqual(hashes[0], hashes[1])
        self.assertNotEqual(hashes[0], hashes[2])

    @unittest.skipUnless(sys.platform == "win32", "COFF resolves undefined symbols before dead stripping")
    def test_coff_auto_cgu_recovers_dead_optional_reference(self):
        kir = synthetic_kir(helpers=64, steps=2) + """\
EXT unresolved_optional_runtime_feature void
FN unused_optional_feature void
EXPR (call unresolved_optional_runtime_feature)
ENDFN
"""
        output, stats, _ = self.build(kir, "optional")
        self.assertEqual(stats["cgu_total"], 0, stats)
        self.assertEqual(self.run_binary(output), (0, b"193\n"))

    def test_release_adaptive_cgu_boundaries(self):
        for definitions, count in ((63, 0), (64, 4), (255, 4), (256, 8)):
            with self.subTest(definitions=definitions):
                # Extern declarations do not contribute to the threshold.
                kir = synthetic_kir(helpers=definitions - 1, steps=2)
                kir += "".join(f"EXT unused_{i} void\n" for i in range(16))
                output, stats, _ = self.build(kir, "tier", mode="release", cgu_count="auto")
                self.assertEqual((stats["cgu_total"], stats["cgu_misses"]), (count, count), stats)
                self.assertEqual(self.run_binary(output), (0, f"{1 + 3 * (definitions - 1)}\n".encode()))

    def test_release_cgu_dispatch_and_worker_determinism(self):
        # With three CGUs, private_remote is outside the vtable's owner.
        kir = TRAIT_DISPATCH.replace("private_call", "private_remote") + """\
FN main i64
LET widget struct:Widget (struct Widget n=(int 42))
LET hidden dyn:Hidden (make_dyn Hidden Widget (var widget))
LET published dyn:Published (make_dyn Published Widget (var widget))
EXPR (call print_i64 (call private_remote (var hidden)))
EXPR (call print_i64 (call public_call (var published)))
RET (int 0)
ENDFN
"""
        kir += "".join(f"FN spare_{i} void\nENDFN\n" for i in range(64))
        single, stats, _ = self.build(kir, "dispatch-single", mode="release", cgu_count=1)
        self.assertEqual(stats["cgu_total"], 0, stats)
        expected = self.run_binary(single)
        self.assertEqual(expected, (0, b"42\n42\n"))
        self.env["KEEL_CGU_JOBS"] = "1"
        serial, stats, _ = self.build(kir, "dispatch", mode="release", cgu_count=3)
        self.assertEqual(stats["cgu_total"], 3, stats)
        self.assertEqual(self.run_binary(serial), expected)
        serial_bytes = serial.read_bytes()
        self.env["KEEL_CGU_JOBS"] = "3"
        parallel, stats, _ = self.build(kir, "dispatch", mode="release", cgu_count=3)
        self.assertEqual(stats["cgu_total"], 3, stats)
        self.assertEqual(self.run_binary(parallel), expected)
        self.assertEqual(parallel.read_bytes(), serial_bytes)

    def test_completed_poll_slot_ir(self):
        original = self.env.get("KEEL_CORO_MODE")
        self.env["KEEL_CORO_MODE"] = "stackless"
        try:
            llvm = self.inspect("KIR 2\nFN once i64\nRET (int 42)\nENDFN\nATTR fn once may_suspend\n")
        finally:
            if original is None:
                self.env.pop("KEEL_CORO_MODE")
            else:
                self.env["KEEL_CORO_MODE"] = original
        poll = llvm.split("define i32 @keel_sl_fn_once(", 1)[1].split("\n}", 1)[0]
        self.assertIn("icmp eq ptr", poll)
        self.assertIn("label %keel.sl.completed, label %keel.sl.unfinished", poll)
        completed = poll.split("\nkeel.sl.completed:", 1)[1].split("\nkeel.sl.unfinished:", 1)[0]
        self.assertIn("ret i32 0", completed)
        self.assertNotIn("call", completed)
        self.assertIn("store ptr inttoptr (i64 1 to ptr)", poll)

    def test_explicit_sleep_token_ir(self):
        llvm = self.inspect(REACTOR_SLEEP_KIR)
        if sys.platform == "win32":
            self.assertIn("define dllexport void @test_drop_reactor(", llvm)
        self.assertIn("call i32 @keel_sl_reactor_sleep_arm(i64 123, i64 456, i64 789, ptr ", llvm)
        self.assertIn("call i32 @keel_sl_reactor_sleep_poll", llvm)
        self.assertIn("call void @keel_reactor_timer_release", llvm)

    @unittest.skipIf(sys.platform == "win32", "The native host poll fixture uses POSIX shared libraries")
    def test_native_sleep_poll(self):
        cmake_dir = resolve_cmake_build_dir(self.compiler, self.backend_rsp)
        obj = self.work / "sleep-poll.o"
        image, _, _ = self.build(REACTOR_SLEEP_KIR, "sleep-poll.so", mode="shared", extra=obj)
        toolchain = musl_poll_toolchain(cmake_dir, self.backend_rsp, self.compiler)
        if toolchain:
            cc, sysroot = toolchain
            driver = self.write("sleep-poll.c", SLEEP_POLL_DRIVER)
            exe = self.work / "sleep-poll"
            self.command(cc, f"--target={platform.machine()}-unknown-linux-musl", f"--sysroot={sysroot}",
                         "-fuse-ld=lld", "--rtlib=compiler-rt", "--unwindlib=none", "-static",
                         "-Wl,--gc-sections", driver, obj, "-Wl,--start-group",
                         cmake_dir / "libkova_rt_core.a", cmake_dir / "libkeel_rt.a",
                         cmake_dir / "libkeel_crypto_rt.a", "-Wl,--end-group",
                         sysroot / "lib/libunwind.a", "-lm", "-o", exe)
            self.run_binary(exe)
            return

        library = ctypes.CDLL(str(image))

        class Slot(ctypes.Structure):
            _fields_ = [("handle", ctypes.c_void_p), ("result", ctypes.c_int64)]

        create = library.test_make_reactor
        create.argtypes, create.restype = [], ctypes.c_int64
        close = library.test_drop_reactor
        close.argtypes, close.restype = [ctypes.c_int64], None
        destroy = library.test_destroy_sleep
        destroy.argtypes, destroy.restype = [ctypes.c_void_p], None
        poll = library.keel_sl_fn_sleep
        poll.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int64, ctypes.c_int64,
                         ctypes.c_int64, ctypes.POINTER(Slot)]
        poll.restype = ctypes.c_int32
        pending, ready, io_closed = 1, 0, 2
        reactor = create()
        self.assertNotEqual(reactor, 0)
        long_sleep = 10_000_000_000
        closing, abandoned, expiring = Slot(), Slot(), Slot()
        try:
            self.assertEqual(poll(None, None, reactor, long_sleep, 0, closing), pending)
            self.assertEqual(poll(None, None, reactor, long_sleep, 0, closing), pending)
            self.assertEqual(poll(None, None, reactor, long_sleep, 0, abandoned), pending)
            destroy(abandoned.handle)
            self.assertEqual(poll(None, None, reactor, 1_000_000, 0, expiring), pending)
            deadline = time.monotonic() + 5
            while (status := poll(None, None, reactor, 1_000_000, 0, expiring)) == pending:
                self.assertLess(time.monotonic(), deadline, "host-polled timer did not expire")
                time.sleep(0.001)
            self.assertEqual((status, expiring.result), (ready, 0))
        finally:
            close(reactor)
        self.assertEqual(poll(None, None, reactor, long_sleep, 0, closing), ready)
        self.assertEqual(closing.result, io_closed)

    @unittest.skip("The compiler exposes emitted DWARF, not the raw KIR location table. "
                   "Exact file-table size, stored numeric file ID and raw instruction count are unobservable.")
    def test_raw_kir_location_table(self):
        pass

    @unittest.skip("The inspection ABI exposes optimized dispatch in LLVM, but does not return "
                   "the analysis summary's open_world, closed_world, target count or monomorphic target map.")
    def test_raw_devirtualization_summary(self):
        pass

    @unittest.skip("The public compiler uses Stage-1. Stage-0 parser and checker behavior, "
                   "its pattern.enum spelling and zeroext on its cancellation call require the legacy frontend.")
    def test_stage0_specific_codegen(self):
        pass


class CaseOutput(io.StringIO):
    def writeln(self, line=""):
        self.write(line + "\n")


def run_case(case):
    result = unittest.TextTestResult(CaseOutput(), descriptions=True, verbosity=2)
    return case.run(result)


def run_cases(result, probe_harness=None):
    unittest.defaultTestLoader.loadTestsFromTestCase(MuslPollToolchainTests).run(result)
    with tempfile.TemporaryDirectory(
        prefix="keel-cgu-", ignore_cleanup_errors=(os.name == "nt")
    ) as directory:
        CguCodegenTests.prepare(directory, probe_harness)
        cases = unittest.defaultTestLoader.loadTestsFromTestCase(CguCodegenTests)
        with ThreadPoolExecutor(max_workers=4) as pool:
            # Report in unittest order, with independent results for subtests and skips.
            for case_result in pool.map(run_case, cases):
                result.stream.write(case_result.stream.getvalue())
                result.stream.flush()
                result.testsRun += case_result.testsRun
                result.errors.extend(case_result.errors)
                result.failures.extend(case_result.failures)
                result.skipped.extend(case_result.skipped)
                result.expectedFailures.extend(case_result.expectedFailures)
                result.unexpectedSuccesses.extend(case_result.unexpectedSuccesses)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("backend_rsp", type=Path, nargs="?")
    parser.add_argument("--llvm-as", type=Path, help="LLVM assembler from the compiler's LLVM build")
    parser.add_argument("--probe-harness", type=Path, help="shared Stage-1 test harness from the build")
    args = parser.parse_args()
    CguCodegenTests.compiler = args.compiler.resolve()
    CguCodegenTests.backend_rsp = (
        args.backend_rsp or os.environ.get("KEEL_BACKEND_RSP") or
        args.compiler.absolute().with_name("keel_backend_libs.rsp")
    )
    CguCodegenTests.backend_rsp = Path(CguCodegenTests.backend_rsp).resolve()
    assembler = args.llvm_as or llvm_assembler(CguCodegenTests.backend_rsp.parent)
    if assembler is None:
        parser.error("LLVM verification requires llvm-as. Supply --llvm-as if LLVM is off PATH.")
    CguCodegenTests.assembler = Path(assembler).resolve()
    probe_harness = args.probe_harness.resolve() if args.probe_harness else None
    result = unittest.TextTestRunner(verbosity=2).run(lambda result: run_cases(result, probe_harness))
    sys.exit(0 if result.wasSuccessful() else 1)
