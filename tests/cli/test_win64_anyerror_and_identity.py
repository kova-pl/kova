"""Win64 callback ABI and running compiler identity regressions."""

import hashlib
import json
import os
import shutil
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))).resolve()


@contextmanager
def temporary_directory():
    directory = tempfile.mkdtemp()

    def remove_readonly(func, path, exc):
        if not isinstance(exc, PermissionError):
            raise exc
        os.chmod(path, stat.S_IWRITE)
        try:
            func(path)
        except PermissionError:
            os.chmod(os.path.dirname(path), stat.S_IWRITE)
            func(path)

    if sys.version_info >= (3, 12):
        error_handler = {"onexc": remove_readonly}
    else:
        error_handler = {"onerror": lambda func, path, exc_info:
                         remove_readonly(func, path, exc_info[1])}
    try:
        yield directory
    finally:
        deadline = time.monotonic() + 5
        delay = 0.05
        while True:
            try:
                shutil.rmtree(directory, **error_handler)
                break
            except PermissionError:
                remaining = deadline - time.monotonic()
                if os.name != "nt" or remaining <= 0:
                    raise
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 0.2)


def replace_with_retry(src, dst):
    deadline = time.monotonic() + 5
    delay = 0.05
    while True:
        try:
            return src.replace(dst)
        except PermissionError:
            remaining = deadline - time.monotonic()
            if os.name != "nt" or remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.2)


class Win64CallbackTests(unittest.TestCase):
    def emit(self, source):
        with temporary_directory() as directory:
            path = Path(directory) / "callback.kova"
            path.write_text(source, encoding="utf-8")
            return subprocess.run(
                [KOVA, "check", path, "--emit-llvm", "-O0", "--target=x86_64-pc-windows-msvc"],
                env=dict(os.environ, KOVA_STD_DIR=str(ROOT / "std")),
                capture_output=True, text=True, timeout=240,
            )

    def test_adoption_returns_one_word(self):
        result = self.emit("""
import std.err.{AnyError}
fn main() -> void {
    let err = AnyError.msg("test")
    err.destroy()
}
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("$method.AnyError.__adopt_raw", result.stdout)
        self.assertRegex(result.stdout, r'define internal i64 .*\.win64_callback"\(i64 ')

    def test_unannotated_callback_result_rejected(self):
        result = self.emit("""
struct Bad { word: i64, }
fn main() -> void {
    let bad: extern "C" fn(i64) -> Bad = |word: i64| { return Bad { word: word } }
}
""")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("foreign record lacks repr(c): struct:Bad", result.stderr)


@unittest.skipUnless(os.name == "nt", "requires the Windows image provider")
class WindowsIdentityTests(unittest.TestCase):
    def compiler_env(self):
        env = dict(
            os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"), KEEL_CACHE_ACCEL="1",
            KOVA_CACHE_TRACE="1", KEEL_CGU_CACHE="1", KEEL_NO_CACHE="0", KEEL_NOOP_FASTPATH="0",
            PATH=str(KOVA.parent) + os.pathsep + os.environ["PATH"],
        )
        response = KOVA.with_name("keel_backend_libs.rsp")
        if response.exists():
            env["KEEL_BACKEND_RSP"] = str(response)
        return env

    @staticmethod
    def file_times(path, restore=None):
        import _winapi
        import ctypes

        class FileBasicInfo(ctypes.Structure):
            _fields_ = [
                ("CreationTime", ctypes.c_int64),
                ("LastAccessTime", ctypes.c_int64),
                ("LastWriteTime", ctypes.c_int64),
                ("ChangeTime", ctypes.c_int64),
                ("FileAttributes", ctypes.c_uint32),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if restore is None:
            info = FileBasicInfo()
            operation = kernel.GetFileInformationByHandleEx
            access = 0x80  # FILE_READ_ATTRIBUTES
        else:
            operation = kernel.SetFileInformationByHandle
            access = 0x100  # FILE_WRITE_ATTRIBUTES
            # Leave FileAttributes zero so only the four timestamps change.
            info = FileBasicInfo(*restore)
        operation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(FileBasicInfo),
                              ctypes.c_uint32]
        operation.restype = ctypes.c_int
        handle = _winapi.CreateFile(str(path), access, 7, 0, 3, 0, 0)
        try:
            if not operation(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            return info.CreationTime, info.LastAccessTime, info.LastWriteTime, info.ChangeTime
        finally:
            _winapi.CloseHandle(handle)

    def run_with_image_swap(self, *, junction=False, overlay=False, swap=True):
        import _winapi
        import ctypes

        with temporary_directory() as directory:
            root = Path(directory)
            original = root / "original"
            other = root / "other"
            original.mkdir()
            other.mkdir()
            running = original / "kova.exe"
            replacement = other / "kova.exe"
            shutil.copy2(KOVA, running)
            shutil.copy2(KOVA, replacement)
            with running.open("rb") as image:
                expected = hashlib.file_digest(image, "sha256").hexdigest()

            link = root / "current"

            def point_at(target):
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", link, target],
                               check=True, capture_output=True, timeout=30)

            if overlay:
                # Identical mapped bytes, different digest.
                with replacement.open("ab") as image:
                    image.write(b"replacement")
            else:
                # Same pathname and size. Change just the COFF TimeDateStamp.
                with replacement.open("r+b") as image:
                    image.seek(0x3c)
                    timestamp = int.from_bytes(image.read(4), "little") + 8
                    image.seek(timestamp)
                    value = image.read(1)[0]
                    image.seek(timestamp)
                    image.write(bytes([value ^ 1]))
            if junction:
                point_at(original)
            compiler = link / "kova.exe" if junction else running

            cache = root / "cache"
            (root / "hello.kova").write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
            command = subprocess.list2cmdline([str(compiler), "build", "hello.kova", "-O0",
                                               "-o", "hello.exe", f"--global-cache-dir={cache}"])
            original_times = self.file_times(running) if overlay and not junction else None
            # CREATE_SUSPENDED maps A before any compiler code can look it up.
            process, thread, _, _ = _winapi.CreateProcess(
                str(compiler), command, None, None, False, 0x4, self.compiler_env(),
                str(root), subprocess.STARTUPINFO())
            try:
                if junction:
                    link.rmdir()
                    point_at(other)
                elif swap:
                    running.rename(original / "old.exe")
                    replacement.rename(running)
                    if original_times is not None:
                        # Rename updates ChangeTime. Restore it last and verify
                        # on a fresh handle before the process can observe it.
                        self.file_times(running, restore=original_times)
                        self.assertEqual(self.file_times(running), original_times)
                resume = ctypes.WinDLL("kernel32", use_last_error=True).ResumeThread
                resume.argtypes = [ctypes.c_void_p]
                resume.restype = ctypes.c_uint32
                self.assertEqual(resume(thread), 1)
                self.assertEqual(_winapi.WaitForSingleObject(process, 240000), _winapi.WAIT_OBJECT_0)
                self.assertEqual(_winapi.GetExitCodeProcess(process), 0)
            finally:
                if _winapi.WaitForSingleObject(process, 0) == _winapi.WAIT_TIMEOUT:
                    _winapi.TerminateProcess(process, 1)
                    _winapi.WaitForSingleObject(process, 10000)
                _winapi.CloseHandle(thread)
                _winapi.CloseHandle(process)
            self.assertTrue((root / "hello.exe").is_file())
            # An unverifiable compiler must bypass the cache. If the provider
            # located the original image, only its digest may be published.
            refs = list(cache.glob("compiler-digests/*/*.ref"))
            if swap and not refs:
                return
            self.assertEqual([ref.read_text("ascii") for ref in refs], [expected])

    def test_redirected_junction_before_first_lookup(self):
        self.run_with_image_swap(junction=True, overlay=True)

    def test_replaced_image_before_first_lookup(self):
        self.run_with_image_swap()

    def test_replaced_overlay_before_first_lookup(self):
        # The same suspended launch must publish the digest without a swap.
        self.run_with_image_swap(overlay=True, swap=False)
        self.run_with_image_swap(overlay=True)

    def test_relocated_image_reuse_and_replacement(self):
        with temporary_directory() as directory:
            root = Path(directory)
            cache = root / "cache"
            compiler = root / "编译器 path" / "kova.exe"
            compiler.parent.mkdir()
            shutil.copy2(KOVA, compiler)
            # Change only a trailing PE overlay, keeping file size and mtime fixed.
            with compiler.open("ab") as image:
                image.write(b"A")
            env = self.compiler_env()

            def build(name, command, hit=False):
                cwd = root / name
                cwd.mkdir()
                (cwd / "hello.kova").write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
                result = subprocess.run(
                    [command, "build", "hello.kova", "-O0", "-o", "hello.exe",
                     f"--global-cache-dir={cache}"],
                    cwd=cwd, executable=compiler, env=env, capture_output=True, timeout=240,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                prefix = b"[cache-trace] "
                traces = [json.loads(line[len(prefix):]) for line in result.stderr.splitlines()
                          if line.startswith(prefix)]
                self.assertEqual([t["hits"] for t in traces if t["layer"] == "compiler-digest"],
                                 [int(hit)], result.stderr)
                return {p: p.stat().st_mtime_ns for p in cache.glob("compiler-digests/*/*.ref")}

            def digest():
                with compiler.open("rb") as image:
                    return hashlib.file_digest(image, "sha256").hexdigest()

            # An updater holding DELETE requires every reader to share delete.
            import _winapi
            handle = _winapi.CreateFile(str(compiler), 0x10000, 7, 0, 3, 0, 0)
            try:
                first = build("first", str(compiler))
            finally:
                _winapi.CloseHandle(handle)
            self.assertEqual(len(first), 1)
            self.assertEqual(next(iter(first)).read_text("ascii"), digest())
            self.assertEqual(build("second", "alternate-name.exe", hit=True), first)

            replacement = compiler.with_suffix(".new")
            shutil.copy2(compiler, replacement)
            with replacement.open("r+b") as image:
                image.seek(-1, os.SEEK_END)
                image.write(b"B")
            shutil.copystat(compiler, replacement)
            replace_with_retry(replacement, compiler)
            changed = build("third", str(compiler))
            new, = changed.keys() - first.keys()
            self.assertEqual(new.read_text("ascii"), digest())


if __name__ == "__main__":
    unittest.main()
