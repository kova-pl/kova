import os
from pathlib import Path
import subprocess
import unittest


class BoundaryTests(unittest.TestCase):
    def test_kov2121_ordinary_protocol_rules(self):
        root = Path(__file__).resolve().parents[2]
        fixture = root / "tests/stage1_conformance/kov2121_protocol_test.kova"
        result = subprocess.run([os.environ["KOVA_BIN"], "run", "--opt=0", str(fixture)],
                                cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("KOV-2121 PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
