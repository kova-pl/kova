"""Compile external callers and trusted internal fixtures with the same compiler."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = os.environ.get("KOVA", ROOT / "build/kova")


class D7Boundaries(unittest.TestCase):
    def reject(self, source, diagnostic, trusted=False):
        directory = ROOT / "tests/fixtures" if trusted else None
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            entry = Path(tmp) / "main.kova"
            entry.write_text(source)
            result = subprocess.run([KOVA, "check", entry], cwd=ROOT, timeout=270,
                                    capture_output=True, text=True)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(diagnostic, output)

    def test_stream_is_opaque(self):
        for statement in ("let forged = TcpStream { fd: 1 }", "let raw = stream.fd"):
            with self.subTest(statement=statement):
                self.reject("import std.net.{TcpStream}\n"
                            "fn examine(stream: TcpStream) { " + statement + " }\n"
                            "fn main() {}\n", "E0212")

    def test_frame_requires_validation_even_for_internal_importers(self):
        for field in ("alloc_id", "byte_len", "base_alignment", "schema_version"):
            with self.subTest(field=field):
                self.reject("import std.sys.verified_frame.{ValidatedFrame}\n"
                            "fn examine(frame: ValidatedFrame) { let raw = frame." + field +
                            " }\nfn main() {}\n", "E0212", trusted=True)
        self.reject("import std.sys.verified_frame.{ValidatedFrame}\n"
                    "fn main() { let forged = ValidatedFrame { alloc_id: 1, byte_len: 0, "
                    "base_alignment: 1, schema_version: 0 } }\n", "E0212", trusted=True)
