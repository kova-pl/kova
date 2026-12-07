"""Exercise optimization modules through the public compiler driver."""

import platform
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


KOVA = Path(sys.argv.pop(1)).resolve()


class CompilerOpts(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "main.keel"

    def kova(self, *args):
        result = subprocess.run([KOVA, *args], cwd=self.root, capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_native_scalar_and_wasm_pointer_layout(self):
        triple = {
            ("Darwin", "arm64"): "arm64-apple-darwin",
            ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
            ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
            ("Windows", "AMD64"): "x86_64-pc-windows-msvc",
        }.get((platform.system(), platform.machine()))
        if triple is None:
            self.skipTest("native ABI outside the scalar layout table")
        source = """
comptime fn verify() -> Result[i64, String] {
    if std.meta.align_of[u64]() != 8 || std.meta.size_of[usize]() != WORD_BYTES {
        return Err("unexpected scalar layout")
    }
    return Ok(WORD_BYTES)
}
const VERIFIED = comptime verify()
fn main() {
    assert_eq(VERIFIED, WORD_BYTES)
    assert_eq(alignof[u16](), 2)
}
"""
        self.source.write_text(source.replace("WORD_BYTES", "8"))
        self.kova("check", self.source, "--target=" + triple)
        output = self.root / ("app.exe" if platform.system() == "Windows" else "app")
        self.kova("build", self.source, "--target=" + triple, "-o", output)
        subprocess.run([output], check=True, timeout=30)
        self.source.write_text(source.replace("WORD_BYTES", "4"))
        self.kova("check", self.source, "--target=wasm32-unknown-unknown")


if __name__ == "__main__":
    unittest.main()
