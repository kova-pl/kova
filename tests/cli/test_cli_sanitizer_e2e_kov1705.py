"""KOV-1705: End-to-end CLI memory sanitizer verification (`--sanitize=address|leak|mem`).

Platform & Target Notes (macOS vs Linux):
- AddressSanitizer (`--sanitize=address`):
  - macOS (arm64/x86_64): dynamically links upstream LLVM `libclang_rt.asan_osx_dynamic.dylib`
    (matching the LLVM 23 bridge ABI `__asan_version_mismatch_check_v8`) with `-rpath` and
    generates a `.dSYM` bundle via `dsymutil` so Kova source file:line backtraces resolve
    even after temporary object files are removed.
  - Linux (glibc x86_64/aarch64): statically links `libclang_rt.asan_static` + `libclang_rt.asan`
    with `--whole-archive` / `--export-dynamic` against dynamic glibc (`-lpthread -lrt -ldl -lm`).
  - Linux musl (`--libc=musl` / `*-linux-musl` / `-static`): rejected at compile time with an
    actionable diagnostic because ASan/LSan runtimes require dynamic libc/pthread interposition.
- LeakSanitizer (`--sanitize=leak` and `--sanitize=address,leak`):
  - Linux (glibc): supported natively via `libclang_rt.lsan` or ASan's built-in LSan.
  - macOS: supported when upstream LLVM (e.g. Homebrew LLVM 23) provides
    `libclang_rt.lsan_osx_dynamic.dylib` and `libclang_rt.asan_osx_dynamic.dylib` with LSan;
    AppleClang-only hosts without upstream LLVM do not ship standalone LSan or ASan leak checks.
- Backwards-compatible `--sanitize=mem` / `--sanitize=mem,quarantine`:
  - Preserved unchanged across `kova run`, `kova test`, and `kova build`.
"""

import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE_SUFFIX = ".exe" if sys.platform == "win32" else ""
IS_WINDOWS = sys.platform == "win32"


def _default_compiler() -> Path:
    return Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def _base_env() -> dict:
    env = dict(os.environ)
    env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    env["KOVA_NO_CACHE"] = "1"
    if not IS_WINDOWS and not env.get("ASAN_SYMBOLIZER_PATH"):
        candidates = []
        if env.get("KOVA_TEST_LLVM_BIN"):
            candidates.append(Path(env["KOVA_TEST_LLVM_BIN"]) / "llvm-symbolizer")
        candidates.extend([
            Path("/opt/kova-host-tools/bin/llvm-symbolizer"),
            Path("/opt/kova-sdk/bin/llvm-symbolizer"),
            Path("/opt/homebrew/opt/llvm/bin/llvm-symbolizer"),
            Path("/opt/homebrew/opt/llvm@23/bin/llvm-symbolizer"),
            Path("/usr/local/opt/llvm/bin/llvm-symbolizer"),
        ])
        which_sym = shutil.which("llvm-symbolizer")
        if which_sym:
            candidates.append(Path(which_sym))
        for cand in candidates:
            if cand.is_file():
                env["ASAN_SYMBOLIZER_PATH"] = str(cand)
                break
    return env


class CliSanitizerE2ETests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kova-kov1705-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.compiler = _default_compiler()
        if not self.compiler.is_file():
            self.skipTest(f"kova compiler binary not found at {self.compiler}")

    def source(self, code: str, name: str = "probe.kova") -> Path:
        path = self.work / name
        path.write_text(code, encoding="utf-8")
        return path

    def run_cmd(self, *args, status=0, env=None, cwd=None):
        merged_env = _base_env()
        if env:
            merged_env.update(env)
        result = subprocess.run(
            [str(a) for a in args],
            cwd=cwd or self.work,
            env=merged_env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
        tail = "\n".join((result.stdout + "\n" + result.stderr).splitlines()[-80:])
        if status is None:
            self.assertNotEqual(result.returncode, 0, f"expected non-zero exit, got 0:\n{tail}")
        else:
            self.assertEqual(result.returncode, status, f"expected exit {status}, got {result.returncode}:\n{tail}")
        return result

    def _lsan_unavailable_message(self, text: str) -> bool:
        return (
            "AppleClang does not ship standalone LSan" in text
            or "detect_leaks is not supported on this platform" in text
            or "LeakSanitizer has encountered a fatal error" in text
            or "Operation not permitted" in text
            or "ptrace" in text.lower()
        )

    def test_ir_frame_pointer_and_debug_info_preservation(self):
        src = self.source("""
package san_ir_check

fn helper(x: i64) -> i64 {
    return x * 3 + 1
}

fn main() -> i64 {
    return helper(10) - 31
}
""", "ir_check.kova")

        # Default non-sanitizer -O2: no ASan instrumentation, no forced frame-pointer=all.
        plain = self.run_cmd(self.compiler, "check", src, "--emit-llvm", "-O2")
        self.assertNotIn("sanitize_address", plain.stdout)
        self.assertNotIn("__asan_", plain.stdout)
        self.assertNotIn('"frame-pointer"="all"', plain.stdout)

        # --sanitize=address at -O2: ASan + frame-pointer=all + DWARF debug info.
        asan = self.run_cmd(self.compiler, "check", src, "--emit-llvm", "-O2", "--sanitize=address")
        self.assertIn("sanitize_address", asan.stdout)
        self.assertIn("__asan_", asan.stdout)
        self.assertIn('"frame-pointer"="all"', asan.stdout)
        self.assertIn("DICompileUnit", asan.stdout)
        self.assertIn("!dbg !", asan.stdout)

        # --sanitize=leak at -O2: frame-pointer=all + DWARF debug info, no ASan instrumentation.
        lsan = self.run_cmd(self.compiler, "check", src, "--emit-llvm", "-O2", "--sanitize=leak")
        self.assertNotIn("sanitize_address", lsan.stdout)
        self.assertNotIn("__asan_", lsan.stdout)
        self.assertIn('"frame-pointer"="all"', lsan.stdout)
        self.assertIn("DICompileUnit", lsan.stdout)
        self.assertIn("!dbg !", lsan.stdout)

        # Comma-separated --sanitize=address,leak at -O2.
        combo = self.run_cmd(self.compiler, "check", src, "--emit-llvm", "-O2", "--sanitize=address,leak")
        self.assertIn("sanitize_address", combo.stdout)
        self.assertIn('"frame-pointer"="all"', combo.stdout)
        self.assertIn("DICompileUnit", combo.stdout)

    def test_clean_valid_program_build_and_test_all_modes(self):
        src = self.source("""
package san_clean

extern "C" fn malloc(size: usize) -> *mut u8
extern "C" fn free(p: *mut u8) -> void

@repr(.c)
struct ArenaMark {
    chunk: usize,
    used_bytes: i64,
}

extern "C" fn kova_arena_create_budget(budget: i64) -> usize
extern "C" fn kova_arena_destroy_mgr(mgr: usize) -> void
extern "C" fn kova_arena_alloc_aligned(mgr: usize, size: usize, alignment: usize) -> usize
extern "C" fn kova_arena_mark(mgr: usize) -> ArenaMark
extern "C" fn kova_arena_rewind(mgr: usize, mark: ArenaMark) -> bool

fn exercise_clean() -> i64 {
    let raw = unsafe { malloc(64) }
    if builtin.addr(raw) == 0 { return 1 }
    let addr = builtin.lossy_to[i64](builtin.addr(raw))
    unsafe { ptr_store[i64](addr, 0, 12345) }
    let got = unsafe { ptr_load[i64](addr, 0) }
    unsafe { free(raw) }
    if got != 12345 { return 2 }

    let mgr = unsafe { kova_arena_create_budget(131072) }
    if mgr == 0 { return 3 }
    let p1 = unsafe { kova_arena_alloc_aligned(mgr, 16, 8) }
    if p1 == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 4 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p1), 0, 77) }
    let m = unsafe { kova_arena_mark(mgr) }
    let p2 = unsafe { kova_arena_alloc_aligned(mgr, 32, 8) }
    if p2 == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 5 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p2), 0, 88) }
    let rewound = unsafe { kova_arena_rewind(mgr, m) }
    if !rewound { unsafe { kova_arena_destroy_mgr(mgr) }; return 6 }
    // p1 remains valid; fresh allocation after rewind unpoisons cleanly.
    let v1 = unsafe { ptr_load[i64](builtin.lossy_to[i64](p1), 0) }
    let p3 = unsafe { kova_arena_alloc_aligned(mgr, 32, 8) }
    if p3 == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 7 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p3), 0, 99) }
    let v3 = unsafe { ptr_load[i64](builtin.lossy_to[i64](p3), 0) }
    unsafe { kova_arena_destroy_mgr(mgr) }
    if v1 != 77 || v3 != 99 { return 8 }
    return 0
}

fn main() -> i64 {
    return exercise_clean()
}

@test("clean program passes under sanitizers")
fn test_clean() -> void {
    assert_eq(exercise_clean(), 0)
}
""", "clean_fixture.kova")

        # Test kova build + execute and kova test across sanitizer modes.
        modes = [("mem", "-O0")]
        if not IS_WINDOWS:
            modes = [
                ("address", "-O0"),
                ("address", "-O2"),
                ("address,leak", "-O0"),
                ("leak,address", "-O0"),
                ("mem", "-O0"),
                ("address,mem", "-O0"),
            ]
        for mode, opt in modes:
            with self.subTest(mode=mode, opt=opt):
                exe = self.work / f"clean_{mode.replace(',', '_')}_{opt.lstrip('-')}{EXE_SUFFIX}"
                self.run_cmd(self.compiler, "build", src, f"--sanitize={mode}", opt, "-o", exe)
                run_env = {"ASAN_OPTIONS": "detect_leaks=0"} if ("address" in mode and "leak" not in mode) else None
                res_exe = subprocess.run(
                    [str(exe)], cwd=self.work, env={**_base_env(), **(run_env or {})},
                    capture_output=True, text=True, timeout=120,
                )
                if "leak" in mode and res_exe.returncode != 0 and self._lsan_unavailable_message(res_exe.stderr):
                    continue
                self.assertEqual(res_exe.returncode, 0, res_exe.stderr)
                res_test = subprocess.run(
                    [str(self.compiler), "test", str(src), f"--sanitize={mode}", opt],
                    cwd=self.work, env={**_base_env(), **(run_env or {})},
                    capture_output=True, text=True, timeout=120,
                )
                if "leak" in mode and res_test.returncode != 0 and self._lsan_unavailable_message(res_test.stderr):
                    continue
                self.assertEqual(res_test.returncode, 0, res_test.stderr)

        # Backwards-compatible --sanitize=mem,quarantine on kova test.
        self.run_cmd(self.compiler, "test", src, "--sanitize=mem,quarantine")

        if IS_WINDOWS:
            return

        # Standalone --sanitize=leak (when host provides LSan runtime and ptrace).
        exe_leak = self.work / f"clean_leak{EXE_SUFFIX}"
        build_leak = subprocess.run(
            [str(self.compiler), "build", str(src), "--sanitize=leak", "-o", str(exe_leak)],
            cwd=self.work, env=_base_env(), capture_output=True, text=True, timeout=120,
        )
        if build_leak.returncode != 0 and self._lsan_unavailable_message(build_leak.stderr):
            self.skipTest("host toolchain lacks standalone LSan runtime")
        self.assertEqual(build_leak.returncode, 0, build_leak.stderr)
        run_leak = subprocess.run(
            [str(exe_leak)], cwd=self.work, env=_base_env(), capture_output=True, text=True, timeout=120,
        )
        if run_leak.returncode != 0 and self._lsan_unavailable_message(run_leak.stderr):
            return
        self.assertEqual(run_leak.returncode, 0, run_leak.stderr)
        self.run_cmd(self.compiler, "test", src, "--sanitize=leak")

    @unittest.skipIf(IS_WINDOWS, "native executable ASan linking is supported on macOS and Linux")
    def test_asan_positive_heap_oob_with_kova_source_line(self):
        src = self.source("""
package san_oob

extern "C" fn malloc(size: usize) -> *mut u8
extern "C" fn free(p: *mut u8) -> void

@inline(never)
fn trigger_heap_oob(raw: *mut u8) -> void {
    let addr = builtin.lossy_to[i64](builtin.addr(raw))
    unsafe { ptr_store[i64](addr, 4, 0x12345678) }
}

fn main() -> i64 {
    let raw = unsafe { malloc(8) }
    trigger_heap_oob(raw)
    unsafe { free(raw) }
    return 0
}

@test("controlled heap OOB fault")
fn test_oob() -> void {
    let raw = unsafe { malloc(8) }
    trigger_heap_oob(raw)
    unsafe { free(raw) }
}
""", "oob_fixture.kova")

        for opt in ("-O0", "-O2"):
            with self.subTest(opt=opt):
                exe = self.work / f"oob_{opt.lstrip('-')}"
                self.run_cmd(self.compiler, "build", src, "--sanitize=address", opt, "-o", exe)
                run = self.run_cmd(exe, status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"})
                self.assertIn("AddressSanitizer: heap-buffer-overflow", run.stderr)
                self.assertIn("trigger_heap_oob", run.stderr)
                # Verify Kova source file + line resolution from DWARF + frame pointers.
                self.assertRegex(run.stderr, r"oob_fixture\.kova:\d+")

        test_run = self.run_cmd(
            self.compiler, "test", src, "--sanitize=address",
            status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"},
        )
        self.assertIn("AddressSanitizer: heap-buffer-overflow", test_run.stderr)
        self.assertIn("trigger_heap_oob", test_run.stderr)

    @unittest.skipIf(IS_WINDOWS, "native executable ASan linking is supported on macOS and Linux")
    def test_asan_positive_heap_uaf(self):
        src = self.source("""
package san_uaf

extern "C" fn malloc(size: usize) -> *mut u8
extern "C" fn free(p: *mut u8) -> void

@inline(never)
fn trigger_heap_uaf() -> i64 {
    let raw = unsafe { malloc(32) }
    let addr = builtin.lossy_to[i64](builtin.addr(raw))
    unsafe { ptr_store[i64](addr, 0, 42) }
    unsafe { free(raw) }
    return unsafe { ptr_load[i64](addr, 0) }
}

fn main() -> i64 {
    return trigger_heap_uaf()
}

@test("controlled heap UAF fault")
fn test_uaf() -> void {
    let _ = trigger_heap_uaf()
}
""", "uaf_fixture.kova")

        exe = self.work / "uaf_exe"
        self.run_cmd(self.compiler, "build", src, "--sanitize=address", "-o", exe)
        run = self.run_cmd(exe, status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"})
        self.assertIn("AddressSanitizer: heap-use-after-free", run.stderr)
        self.assertIn("trigger_heap_uaf", run.stderr)
        self.assertRegex(run.stderr, r"uaf_fixture\.kova:\d+")

        test_run = self.run_cmd(
            self.compiler, "test", src, "--sanitize=address",
            status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"},
        )
        self.assertIn("AddressSanitizer: heap-use-after-free", test_run.stderr)

    @unittest.skipIf(IS_WINDOWS, "native executable ASan linking is supported on macOS and Linux")
    def test_asan_positive_arena_rewind_uaf_and_destroy_uaf(self):
        rewind_src = self.source("""
package san_arena_rewind

@repr(.c)
struct ArenaMark {
    chunk: usize,
    used_bytes: i64,
}

extern "C" fn kova_arena_create_budget(budget: i64) -> usize
extern "C" fn kova_arena_destroy_mgr(mgr: usize) -> void
extern "C" fn kova_arena_alloc_aligned(mgr: usize, size: usize, alignment: usize) -> usize
extern "C" fn kova_arena_mark(mgr: usize) -> ArenaMark
extern "C" fn kova_arena_rewind(mgr: usize, mark: ArenaMark) -> bool

@inline(never)
fn trigger_arena_rewind_uaf() -> i64 {
    let mgr = unsafe { kova_arena_create_budget(131072) }
    let p1 = unsafe { kova_arena_alloc_aligned(mgr, 16, 8) }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p1), 0, 111) }
    let m = unsafe { kova_arena_mark(mgr) }
    let p2 = unsafe { kova_arena_alloc_aligned(mgr, 32, 8) }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p2), 0, 222) }
    let ok = unsafe { kova_arena_rewind(mgr, m) }
    if !ok { unsafe { kova_arena_destroy_mgr(mgr) }; return 2 }
    // p1 before the mark is still valid.
    let v1 = unsafe { ptr_load[i64](builtin.lossy_to[i64](p1), 0) }
    // p2 after the mark was ASan-poisoned on rewind -> must trigger use-after-poison!
    let stale = unsafe { ptr_load[i64](builtin.lossy_to[i64](p2), 0) }
    unsafe { kova_arena_destroy_mgr(mgr) }
    return v1 + stale
}

fn main() -> i64 {
    return trigger_arena_rewind_uaf()
}

@test("arena rewind use-after-poison")
fn test_rewind_uaf() -> void {
    let _ = trigger_arena_rewind_uaf()
}
""", "arena_rewind_uaf.kova")

        exe = self.work / "arena_rewind_uaf"
        self.run_cmd(self.compiler, "build", rewind_src, "--sanitize=address", "-o", exe)
        run = self.run_cmd(exe, status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"})
        self.assertIn("AddressSanitizer: use-after-poison", run.stderr)
        self.assertIn("trigger_arena_rewind_uaf", run.stderr)
        self.assertRegex(run.stderr, r"arena_rewind_uaf\.kova:\d+")

        test_run = self.run_cmd(
            self.compiler, "test", rewind_src, "--sanitize=address",
            status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"},
        )
        self.assertIn("AddressSanitizer: use-after-poison", test_run.stderr)

        # Arena destroy-UAF (free path poisoning).
        destroy_src = self.source("""
package san_arena_destroy

extern "C" fn kova_arena_create_budget(budget: i64) -> usize
extern "C" fn kova_arena_destroy_mgr(mgr: usize) -> void
extern "C" fn kova_arena_alloc_aligned(mgr: usize, size: usize, alignment: usize) -> usize

@inline(never)
fn trigger_arena_destroy_uaf() -> i64 {
    let mgr = unsafe { kova_arena_create_budget(131072) }
    let p = unsafe { kova_arena_alloc_aligned(mgr, 32, 8) }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p), 0, 333) }
    unsafe { kova_arena_destroy_mgr(mgr) }
    return unsafe { ptr_load[i64](builtin.lossy_to[i64](p), 0) }
}

fn main() -> i64 {
    return trigger_arena_destroy_uaf()
}
""", "arena_destroy_uaf.kova")

        exe_destroy = self.work / "arena_destroy_uaf"
        self.run_cmd(self.compiler, "build", destroy_src, "--sanitize=address", "-o", exe_destroy)
        run_d = self.run_cmd(exe_destroy, status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"})
        self.assertIn("AddressSanitizer: use-after-poison", run_d.stderr)
        self.assertIn("trigger_arena_destroy_uaf", run_d.stderr)

    def test_arena_multichunk_rewind_and_raw_chunk_pool_reuse(self):
        # Exercises multi-chunk rewind (>64 KiB across multiple chunks) under ASan and
        # mem+quarantine, plus direct raw 64 KiB chunk-pool release/re-acquire reuse.
        src = self.source("""
package san_multichunk

@repr(.c)
struct ArenaMark {
    chunk: usize,
    used_bytes: i64,
}

extern "C" fn kova_arena_create_budget(budget: i64) -> usize
extern "C" fn kova_arena_destroy_mgr(mgr: usize) -> void
extern "C" fn kova_arena_alloc_aligned(mgr: usize, size: usize, alignment: usize) -> usize
extern "C" fn kova_arena_mark(mgr: usize) -> ArenaMark
extern "C" fn kova_arena_rewind(mgr: usize, mark: ArenaMark) -> bool
extern "C" fn kova_mem_acquire_raw_chunk() -> usize
extern "C" fn kova_mem_release_raw_chunk(base: usize) -> void

fn exercise_multichunk() -> i64 {
    let mgr = unsafe { kova_arena_create_budget(1048576) }
    if mgr == 0 { return 1 }
    let p_keep = unsafe { kova_arena_alloc_aligned(mgr, 64, 8) }
    if p_keep == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 2 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](p_keep), 0, 555) }
    let m = unsafe { kova_arena_mark(mgr) }

    // Allocate 24 x 4 KiB = 96 KiB (> 64 KiB chunk size) to force tail chunks.
    let mut i: i64 = 0
    while i < 24 {
        let p = unsafe { kova_arena_alloc_aligned(mgr, 4096, 8) }
        if p == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 3 }
        unsafe { ptr_store[i64](builtin.lossy_to[i64](p), 0, i + 1) }
        i += 1
    }
    let ok = unsafe { kova_arena_rewind(mgr, m) }
    if !ok { unsafe { kova_arena_destroy_mgr(mgr) }; return 4 }

    // Value before mark must survive; allocating across multiple chunks again must succeed.
    let kept = unsafe { ptr_load[i64](builtin.lossy_to[i64](p_keep), 0) }
    if kept != 555 { unsafe { kova_arena_destroy_mgr(mgr) }; return 5 }
    i = 0
    while i < 20 {
        let p = unsafe { kova_arena_alloc_aligned(mgr, 4096, 8) }
        if p == 0 { unsafe { kova_arena_destroy_mgr(mgr) }; return 6 }
        unsafe { ptr_store[i64](builtin.lossy_to[i64](p), 0, 900 + i) }
        i += 1
    }
    let ok2 = unsafe { kova_arena_rewind(mgr, m) }
    if !ok2 { unsafe { kova_arena_destroy_mgr(mgr) }; return 7 }
    unsafe { kova_arena_destroy_mgr(mgr) }

    // Raw 64 KiB chunk-pool release + re-acquire must unpoison the entire chunk cleanly.
    let raw1 = unsafe { kova_mem_acquire_raw_chunk() }
    if raw1 == 0 { return 8 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](raw1), 16, 4242) }
    unsafe { kova_mem_release_raw_chunk(raw1) }
    let raw2 = unsafe { kova_mem_acquire_raw_chunk() }
    if raw2 == 0 { return 9 }
    unsafe { ptr_store[i64](builtin.lossy_to[i64](raw2), 16, 4343) }
    let v = unsafe { ptr_load[i64](builtin.lossy_to[i64](raw2), 16) }
    unsafe { kova_mem_release_raw_chunk(raw2) }
    if v != 4343 { return 10 }
    return 0
}

fn main() -> i64 { return exercise_multichunk() }

@test("multi-chunk rewind and raw chunk reuse")
fn test_multichunk() -> void {
    assert_eq(exercise_multichunk(), 0)
}
""", "multichunk_reuse.kova")

        modes = ("mem",) if IS_WINDOWS else ("address", "mem", "address,mem")
        for mode in modes:
            with self.subTest(mode=mode):
                exe = self.work / f"multichunk_{mode.replace(',', '_')}{EXE_SUFFIX}"
                run_env = {"ASAN_OPTIONS": "detect_leaks=0"} if "address" in mode else None
                self.run_cmd(self.compiler, "build", src, f"--sanitize={mode}", "-o", exe)
                self.run_cmd(exe, env=run_env)
                self.run_cmd(self.compiler, "test", src, f"--sanitize={mode}", env=run_env)

        test_modes = ("mem,quarantine",) if IS_WINDOWS else ("mem,quarantine", "address,mem,quarantine")
        for mode in test_modes:
            with self.subTest(test_mode=mode):
                run_env = {"ASAN_OPTIONS": "detect_leaks=0"} if "address" in mode else None
                self.run_cmd(self.compiler, "test", src, f"--sanitize={mode}", env=run_env)

        if IS_WINDOWS:
            return

        # LSan + quarantine exit check: quarantined PROT_NONE chunks must be
        # released during atexit before LSan scans global pointers.
        for mode in ("address,leak,mem,quarantine", "leak,mem,quarantine"):
            with self.subTest(lsan_quarantine_mode=mode):
                res = subprocess.run(
                    [str(self.compiler), "test", str(src), f"--sanitize={mode}"],
                    cwd=self.work, env=_base_env(), capture_output=True, text=True, timeout=60,
                )
                if res.returncode != 0 and self._lsan_unavailable_message(res.stderr):
                    continue
                self.assertEqual(res.returncode, 0, res.stderr)

        # Positive test: stale pointer in reclaimed tail chunk after multi-chunk rewind.
        stale_src = self.source("""
package san_multichunk_stale

@repr(.c)
struct ArenaMark {
    chunk: usize,
    used_bytes: i64,
}

extern "C" fn kova_arena_create_budget(budget: i64) -> usize
extern "C" fn kova_arena_destroy_mgr(mgr: usize) -> void
extern "C" fn kova_arena_alloc_aligned(mgr: usize, size: usize, alignment: usize) -> usize
extern "C" fn kova_arena_mark(mgr: usize) -> ArenaMark
extern "C" fn kova_arena_rewind(mgr: usize, mark: ArenaMark) -> bool

@inline(never)
fn trigger_tail_rewind_uaf() -> i64 {
    let mgr = unsafe { kova_arena_create_budget(1048576) }
    let m = unsafe { kova_arena_mark(mgr) }
    let mut last: usize = 0
    let mut i: i64 = 0
    while i < 20 {
        last = unsafe { kova_arena_alloc_aligned(mgr, 4096, 8) }
        unsafe { ptr_store[i64](builtin.lossy_to[i64](last), 0, i) }
        i += 1
    }
    let _ = unsafe { kova_arena_rewind(mgr, m) }
    let stale = unsafe { ptr_load[i64](builtin.lossy_to[i64](last), 0) }
    unsafe { kova_arena_destroy_mgr(mgr) }
    return stale
}

fn main() -> i64 { return trigger_tail_rewind_uaf() }
""", "multichunk_stale.kova")

        exe_stale = self.work / "multichunk_stale"
        self.run_cmd(self.compiler, "build", stale_src, "--sanitize=address", "-o", exe_stale)
        run_stale = self.run_cmd(exe_stale, status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"})
        self.assertIn("AddressSanitizer: use-after-poison", run_stale.stderr)
        self.assertIn("trigger_tail_rewind_uaf", run_stale.stderr)

    @unittest.skipIf(IS_WINDOWS, "native executable LSan/ASan linking is supported on macOS and Linux")
    def test_lsan_positive_heap_leak_and_options_passthrough(self):
        leak_src = self.source("""
package san_leak

extern "C" fn malloc(size: usize) -> *mut u8

@inline(never)
fn allocate_and_leak() -> void {
    // Reuse the same pointer and address slots so a stale copy of the last
    // allocation cannot keep the first alive. ASan can put a separate
    // scrub buffer on the fake stack, leaving native spills untouched.
    let mut i: i64 = 0
    while i < 2 {
        let p = unsafe { malloc(256) }
        let addr = builtin.lossy_to[i64](builtin.addr(p))
        unsafe { ptr_store[i64](addr, 0, 999) }
        i += 1
    }
}

fn main() -> i64 {
    allocate_and_leak()
    return 0
}

@test("controlled heap leak")
fn test_leak() -> void {
    allocate_and_leak()
}
""", "leak_fixture.kova")

        # 1. Standalone --sanitize=leak + LSAN_OPTIONS pass-through.
        exe_leak = self.work / "leak_standalone"
        build_leak = subprocess.run(
            [str(self.compiler), "build", str(leak_src), "--sanitize=leak", "-o", str(exe_leak)],
            cwd=self.work, env=_base_env(), capture_output=True, text=True, timeout=120,
        )
        if build_leak.returncode != 0 and self._lsan_unavailable_message(build_leak.stderr):
            self.skipTest("host toolchain lacks standalone LSan runtime")
        self.assertEqual(build_leak.returncode, 0, build_leak.stderr)

        run_leak = subprocess.run(
            [str(exe_leak)], cwd=self.work, env={**_base_env(), "LSAN_OPTIONS": "exitcode=23"},
            capture_output=True, text=True, timeout=120,
        )
        if self._lsan_unavailable_message(run_leak.stderr):
            self.skipTest("host environment restricts LSan runtime (e.g. container without SYS_PTRACE)")
        self.assertEqual(run_leak.returncode, 23, run_leak.stderr)
        self.assertIn("LeakSanitizer: detected memory leaks", run_leak.stderr)
        self.assertIn("allocate_and_leak", run_leak.stderr)

        test_leak = self.run_cmd(
            self.compiler, "test", leak_src, "--sanitize=leak",
            status=37, env={"LSAN_OPTIONS": "exitcode=37"},
        )
        self.assertIn("LeakSanitizer: detected memory leaks", test_leak.stderr)

        # 2. Combined --sanitize=address,leak enables detect_leaks=1 by default
        #    BOTH on direct `kova build` executable execution AND on `kova test`,
        #    while still respecting explicit user ASAN_OPTIONS=detect_leaks=0.
        exe_combo = self.work / "leak_combo"
        self.run_cmd(self.compiler, "build", leak_src, "--sanitize=address,leak", "-o", exe_combo)
        run_combo = self.run_cmd(exe_combo, status=None, env={"LSAN_OPTIONS": "exitcode=31"})
        if not self._lsan_unavailable_message(run_combo.stderr):
            self.assertIn("LeakSanitizer: detected memory leaks", run_combo.stderr)
            self.assertEqual(run_combo.returncode, 31, run_combo.stderr)
        self.run_cmd(exe_combo, status=0, env={"ASAN_OPTIONS": "detect_leaks=0"})

        test_combo = self.run_cmd(
            self.compiler, "test", leak_src, "--sanitize=address,leak",
            status=None, env={"LSAN_OPTIONS": "exitcode=29"},
        )
        if not self._lsan_unavailable_message(test_combo.stderr):
            self.assertIn("LeakSanitizer: detected memory leaks", test_combo.stderr)
            self.assertIn("allocate_and_leak", test_combo.stderr)
            self.assertEqual(test_combo.returncode, 29, test_combo.stderr)

        # Explicit user ASAN_OPTIONS=detect_leaks=0 must be passed through without override.
        self.run_cmd(
            self.compiler, "test", leak_src, "--sanitize=address,leak",
            status=0, env={"ASAN_OPTIONS": "detect_leaks=0"},
        )

    def test_build_sanitize_mem_and_kova_run_and_warm_cache(self):
        mem_src = self.source("""
package san_mem_check

extern "C" fn kova_mem_sanitize_enabled() -> bool

fn main() -> i64 {
    return if unsafe { kova_mem_sanitize_enabled() } { 0 } else { 7 }
}
""", "mem_check.kova")

        # kova build --sanitize=mem must bake runtime mem sanitizer enablement into the exe
        # even when no KOVA_SANITIZE_MEM env var is set at execution time.
        exe_mem = self.work / f"mem_enabled{EXE_SUFFIX}"
        exe_plain = self.work / f"mem_plain{EXE_SUFFIX}"
        self.run_cmd(self.compiler, "build", mem_src, "--sanitize=mem", "-o", exe_mem)
        self.run_cmd(self.compiler, "build", mem_src, "-o", exe_plain)
        clean_env = {k: v for k, v in _base_env().items() if "SANITIZE_MEM" not in k}
        r_mem = subprocess.run([str(exe_mem)], cwd=self.work, env=clean_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_mem.returncode, 0, f"expected built --sanitize=mem exe to enable mem sanitizer: {r_mem.stderr}")
        r_plain = subprocess.run([str(exe_plain)], cwd=self.work, env=clean_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_plain.returncode, 7, f"expected plain exe to have mem sanitizer off: {r_plain.stderr}")

        # kova run --sanitize=mem and --sanitize=address (positive fault)
        self.run_cmd(self.compiler, "run", mem_src, "--sanitize=mem", status=0)

        if IS_WINDOWS:
            return

        oob_src = self.source("""
package san_run_oob

extern "C" fn malloc(size: usize) -> *mut u8
extern "C" fn free(p: *mut u8) -> void

fn main() -> i64 {
    let raw = unsafe { malloc(8) }
    let addr = builtin.lossy_to[i64](builtin.addr(raw))
    unsafe { ptr_store[i64](addr, 4, 1) }
    unsafe { free(raw) }
    return 0
}
""", "run_oob.kova")
        run_oob = self.run_cmd(
            self.compiler, "run", oob_src, "--sanitize=address",
            status=None, env={"ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"},
        )
        self.assertIn("AddressSanitizer: heap-buffer-overflow", run_oob.stderr)

        # Warm-cache test (KOVA_NO_CACHE unset, isolated KOVA_CACHE_DIR): toggling plain <-> address
        # and plain <-> mem must never serve cross-mode stale cached objects.
        cache_dir = self.work / "warm_cache"
        warm_env = {k: v for k, v in _base_env().items() if k != "KOVA_NO_CACHE"}
        warm_env["KOVA_CACHE_DIR"] = str(cache_dir)

        exe_w_plain1 = self.work / "warm_plain1"
        exe_w_asan = self.work / "warm_asan"
        exe_w_plain2 = self.work / "warm_plain2"
        exe_w_mem = self.work / "warm_mem"
        for cmd in (
            [self.compiler, "build", oob_src, "-o", exe_w_plain1],
            [self.compiler, "build", oob_src, "--sanitize=address", "-o", exe_w_asan],
            [self.compiler, "build", oob_src, "-o", exe_w_plain2],
            [self.compiler, "build", mem_src, "-o", self.work / "warm_mem_plain"],
            [self.compiler, "build", mem_src, "--sanitize=mem", "-o", exe_w_mem],
        ):
            res = subprocess.run([str(x) for x in cmd], cwd=self.work, env=warm_env, capture_output=True, text=True, timeout=120)
            self.assertEqual(res.returncode, 0, res.stderr)

        r_w_asan = subprocess.run(
            [str(exe_w_asan)], cwd=self.work,
            env={**warm_env, "ASAN_OPTIONS": "halt_on_error=1:detect_leaks=0"},
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(r_w_asan.returncode, 0)
        self.assertIn("AddressSanitizer: heap-buffer-overflow", r_w_asan.stderr)

        if sys.platform == "darwin" and shutil.which("otool"):
            deps = subprocess.run(["otool", "-L", str(exe_w_plain2)], capture_output=True, text=True).stdout
            self.assertNotIn("libclang_rt.asan", deps)
        r_w_mem = subprocess.run([str(exe_w_mem)], cwd=self.work, env=clean_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r_w_mem.returncode, 0, f"warm-cache --sanitize=mem build must not reuse plain .o: {r_w_mem.stderr}")

    @unittest.skipIf(IS_WINDOWS, "native executable ASan linking is supported on macOS and Linux")
    def test_asan_options_exitcode_passthrough(self):
        src = self.source("""
package san_opts_pass

extern "C" fn malloc(size: usize) -> *mut u8
extern "C" fn free(p: *mut u8) -> void

@test("custom ASAN_OPTIONS exitcode passthrough")
fn test_exitcode() -> void {
    let raw = unsafe { malloc(8) }
    let addr = builtin.lossy_to[i64](builtin.addr(raw))
    unsafe { ptr_store[i64](addr, 4, 1) }
    unsafe { free(raw) }
}
""", "asan_opts_fixture.kova")

        res = self.run_cmd(
            self.compiler, "test", src, "--sanitize=address",
            status=42, env={"ASAN_OPTIONS": "abort_on_error=0:exitcode=42:halt_on_error=1:detect_leaks=0"},
        )
        self.assertIn("AddressSanitizer: heap-buffer-overflow", res.stderr)

    def test_musl_static_conflict_guard_and_invalid_flags(self):
        src = self.source("fn main() -> i64 { return 0 }\n", "guard.kova")

        musl_cases = (
            ("build", src, "--libc=musl", "--sanitize=address"),
            ("build", src, "--libc=musl", "--sanitize=leak"),
            ("build", src, "--libc=musl", "--sanitize=address,leak"),
            ("build", src, "--target=x86_64-unknown-linux-musl", "--sanitize=address"),
            ("build", src, "--target=aarch64-unknown-linux-musl", "--sanitize=leak"),
            ("build", src, "--link-lib=-static", "--sanitize=address"),
            ("build", src, "--link-lib=-Bstatic", "--sanitize=leak"),
            ("build", src, "--link-lib=-Wl,-static", "--sanitize=address"),
            ("build", src, "--link-lib=-Wl,-Bstatic", "--sanitize=leak"),
            ("test", src, "--libc=musl", "--sanitize=address"),
        )
        for args in musl_cases:
            with self.subTest(args=args):
                res = self.run_cmd(self.compiler, *args, status=None)
                combined = res.stdout + "\n" + res.stderr
                self.assertIn("musl", combined.lower())
                self.assertIn("--libc=gnu", combined)

        # Implicit KOVA_STATIC_TOOLCHAIN_SYSROOT (without explicit --libc=musl or -static)
        # must be bypassed automatically so --sanitize=address links dynamically cleanly.
        if not IS_WINDOWS:
            fake_sysroot = self.work / "fake_musl_sysroot"
            fake_sysroot.mkdir(exist_ok=True)
            (fake_sysroot / "libc.a").write_bytes(b"!<arch>\n")
            exe_bypass = self.work / f"guard_bypass{EXE_SUFFIX}"
            self.run_cmd(
                self.compiler, "build", src, "--sanitize=address", "-o", exe_bypass,
                env={"KOVA_STATIC_TOOLCHAIN_SYSROOT": str(fake_sysroot)},
            )
            self.run_cmd(exe_bypass, env={"ASAN_OPTIONS": "detect_leaks=0"})

        # Invalid sanitizer targets / backends / combinations.
        bad_cases = (
            ("build", src, "--target=wasm32-unknown-unknown", "--sanitize=address"),
            ("build", src, "--target=wasm32-unknown-unknown", "--sanitize=mem"),
            ("build", src, "--backend=direct", "--sanitize=address"),
            ("build", src, "--backend=direct", "--sanitize=mem"),
            ("test", src, "--sanitize=address,thread"),
            ("test", src, "--sanitize=bogus"),
            ("test", src, "--sanitize=address,"),
            ("run", src, "--sanitize=mem,quarantine"),
            ("check", src, "--sanitize=address"),
            ("check", src, "--emit-llvm", "--sanitize=mem"),
            ("check", src, "--emit-llvm", "--sanitize=address,mem"),
        )
        for args in bad_cases:
            with self.subTest(args=args):
                self.run_cmd(self.compiler, *args, status=None)

    def test_default_non_sanitizer_zero_impact(self):
        src = self.source("""
package default_clean

fn compute(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 1
    while i <= n {
        sum = sum + i
        i = i + 1
    }
    return sum
}

fn main() -> i64 {
    if compute(10) != 55 { return 1 }
    return 0
}
""", "default_clean.kova")

        exe = self.work / f"default_clean_exe{EXE_SUFFIX}"
        self.run_cmd(self.compiler, "build", src, "-O2", "-o", exe)
        self.run_cmd(exe, status=0)

        # Verify default executable does not link any sanitizer runtime or emit ASan hooks.
        if sys.platform == "darwin" and shutil.which("otool"):
            deps = self.run_cmd("otool", "-L", exe).stdout
            self.assertNotIn("libclang_rt.asan", deps)
            self.assertNotIn("libclang_rt.lsan", deps)
            self.assertNotIn("libclang_rt.tsan", deps)
        elif sys.platform.startswith("linux") and shutil.which("ldd"):
            deps = subprocess.run(["ldd", str(exe)], capture_output=True, text=True)
            self.assertNotIn("libclang_rt.asan", deps.stdout)
            self.assertNotIn("libclang_rt.lsan", deps.stdout)

        if shutil.which("nm"):
            syms = subprocess.run(["nm", str(exe)], capture_output=True, text=True).stdout
            self.assertNotIn("__asan_init", syms)
            self.assertNotIn("__asan_report_", syms)
            self.assertNotIn("__lsan_do_leak_check", syms)


if __name__ == "__main__":
    unittest.main()
