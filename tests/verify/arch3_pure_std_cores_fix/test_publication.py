"""Inject failures into the actual checked exchanges made by kova fix."""

import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()
SOURCE = "pub fn add(n: i64) -> i64 { n = n + 1; return n }\n"
MAC = sys.platform == "darwin"


def is_static_elf(path):
    try:
        with path.open("rb") as stream:
            header = stream.read(64)
            if len(header) < 64 or header[:4] != b"\x7fELF" or header[4:6] != b"\x02\x01":
                return False
            offset = struct.unpack_from("<Q", header, 32)[0]
            size, count = struct.unpack_from("<HH", header, 54)
            stream.seek(offset)
            for _ in range(count):
                entry = stream.read(size)
                if len(entry) < 4 or struct.unpack_from("<I", entry)[0] == 3:
                    return False
            return True
    except OSError:
        return False


@unittest.skipUnless(MAC or sys.platform == "linux", "POSIX interposition")
class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(build.cleanup)
        cls.shim = Path(build.name).resolve() / "fault.so"
        subprocess.run(["cc", "-dynamiclib" if MAC else "-shared", "-fPIC",
                        Path(__file__).with_name("publication_fault.c"), "-o", cls.shim,
                        *([] if MAC else ["-ldl"])], check=True, timeout=240)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.path = self.root / "sample.kova"
        self.path.write_text(SOURCE, encoding="utf-8", newline="\n")

    def inject(self, *extra, **flags):
        if not MAC and is_static_elf(KOVA):
            self.skipTest("static kova binary does not support LD_PRELOAD interposition")
        with self.path.open("r+b") as writer:
            env = dict(os.environ, FIX_PARENT=str(os.getpid()),
                       FIX_SOURCE=str(self.path), FIX_WRITER=str(writer.fileno()), **flags)
            env["DYLD_INSERT_LIBRARIES" if MAC else "LD_PRELOAD"] = str(self.shim)
            result = subprocess.run([KOVA, "fix", "--apply", self.path, *extra],
                                    pass_fds=(writer.fileno(),), cwd=ROOT, env=env,
                                    capture_output=True, encoding="utf-8", timeout=240)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        return result.stderr

    def test_write_after_displaced_validation(self):
        original = self.path.stat().st_ino
        error = self.inject()
        self.assertIn("concurrent change", error)
        self.assertEqual(self.path.stat().st_ino, original)
        self.assertEqual(self.path.read_bytes(), b"// late descriptor write\n")

    def test_write_after_rollback_validation(self):
        bad = self.root / "uncertain.kova"
        bad.write_text("pub fn local() -> i64 { let n = 0; n = 1; return n }\n",
                       encoding="utf-8", newline="\n")
        error = self.inject(bad, FIX_ROLLBACK="1")
        self.assertIn("rollback: concurrent change", error)
        self.assertEqual(self.path.read_bytes(), b"// late descriptor write\n")

    def test_writer_outliving_command_keeps_its_inode(self):
        with self.path.open("r+b") as writer:
            result = subprocess.run([KOVA, "fix", "--apply", self.path], cwd=ROOT,
                                    capture_output=True, encoding="utf-8", timeout=240)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(".kfix-", result.stderr)
            writer.write(b"// after exit\n")
            writer.truncate()
            original = os.fstat(writer.fileno()).st_ino
        [backup] = self.root.glob(".kfix-*")
        self.assertEqual(backup.stat().st_ino, original)
        self.assertEqual(backup.read_bytes(), b"// after exit\n")
        self.assertIn(b"let mut n = n;", self.path.read_bytes())

    def check_read_failure(self, which):
        marker = self.root / "injected"
        self.path.chmod(0o755)
        error = self.inject(FIX_READ_ERROR=which, FIX_MARKER=str(marker))
        self.assertTrue(marker.exists(), error)
        self.assertIn("cannot finish publication", error)
        self.assertNotIn("rollback:", error)
        self.assertEqual(self.path.read_bytes(), SOURCE.encode("utf-8"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o755)

    def test_published_read_error_restores_current_file(self):
        self.check_read_failure("live")

    def test_displaced_read_error_restores_current_file(self):
        self.check_read_failure("displaced")


@unittest.skipUnless(os.name == "nt", "Win32 ReplaceFileW")
class WindowsPublicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "sample.kova"
        self.path.write_bytes(SOURCE.encode())
        self.original = self.path.stat().st_ino

    def apply_fix(self):
        return subprocess.run([KOVA, "fix", "--apply", self.path], cwd=ROOT,
                              capture_output=True, encoding="utf-8", timeout=240)

    def test_replacement_retains_original(self):
        result = self.apply_fix()
        self.assertEqual(result.returncode, 0, result.stderr)
        [backup] = self.path.parent.glob(".kfix-*")
        self.assertEqual(backup.stat().st_ino, self.original)
        self.assertEqual(backup.read_bytes(), SOURCE.encode())
        self.assertIn(b"let mut n = n;", self.path.read_bytes())

    def test_sharing_failure_leaves_original_without_rollback(self):
        # The Windows CRT permits reads and writes but denies delete sharing.
        with self.path.open("rb"):
            result = self.apply_fix()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("cannot replace", result.stderr)
        self.assertNotIn("rollback:", result.stderr)
        self.assertEqual(list(self.path.parent.glob(".kfix-*")), [])
        self.assertEqual(self.path.stat().st_ino, self.original)
        self.assertEqual(self.path.read_bytes(), SOURCE.encode())
