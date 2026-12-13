"""Win64 callback ABI and running compiler identity regressions."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Win64CallbackTests(unittest.TestCase):
    def emit(self, source):
        with tempfile.TemporaryDirectory() as directory:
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


if __name__ == "__main__":
    unittest.main()
