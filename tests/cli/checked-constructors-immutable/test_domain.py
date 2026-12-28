import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
KOVA = os.environ.get("KOVA_BIN", "kova")


class DomainTests(unittest.TestCase):
    def invoke(self, command, cases):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "main.kova"
            domain = (HERE / "domain.kova").read_text(encoding="utf-8")
            source.write_text(domain + "\n" + cases, encoding="utf-8")
            return subprocess.run(
                [KOVA, command, str(source)], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120,
            )

    def test_checked_updates(self):
        cases = (HERE / "cases.kova.inc").read_text(encoding="utf-8")
        result = self.invoke("run", cases)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_use_after_move(self):
        result = self.invoke("check", '''
fn main() -> i32 {
    let original = NonEmptyString { value: "kova" }
    let transferred = move original
    assert(original.value == "kova")
    return 0
}
''')
        diagnostics = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, diagnostics)
        self.assertIn("error[E0208]: use of moved field `value`", diagnostics)
