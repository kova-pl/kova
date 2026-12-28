import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]


class FrameworkTests(unittest.TestCase):
    def test_rules_and_guards_without_solver(self):
        env = os.environ.copy()
        env.pop("Z3_BIN", None)
        result = subprocess.run([env["KOVA_BIN"], "run", "--opt=0", "tests/verify/test_framework_signoff.kova"],
                                env=env, cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("KOV-2124..2128 PASS", result.stdout)

    def test_signoff(self):
        subprocess.run([sys.executable, "-B", "scripts/check_framework_verify_signoff.py"], cwd=ROOT, check=True)


if __name__ == "__main__":
    unittest.main()
