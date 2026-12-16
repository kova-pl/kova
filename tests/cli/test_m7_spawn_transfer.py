"""Real TaskMgr submission and ownership paths (no simulated executor)."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
FIXTURES = ROOT / "tests/fixtures/m7"


class SubmissionTests(unittest.TestCase):
    def invoke(self, *args, error=None):
        result = subprocess.run([KOVA, *args], text=True, capture_output=True, cwd=ROOT,
                                env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"),
                                         KOVA_STD_DIR=str(ROOT / "std"), KEEL_FRONTEND_CACHE="0"), timeout=180)
        diagnostic = result.stdout + result.stderr
        if error is None:
            self.assertEqual(result.returncode, 0, diagnostic)
        else:
            self.assertNotEqual(result.returncode, 0, diagnostic)
            self.assertIn(error, diagnostic)
        return result.stdout

    def test_permit_moves_once(self):
        source = FIXTURES / "permit_drop.kova"
        self.assertEqual(self.invoke("run", source).splitlines(), ["run", "drop17"])
        with tempfile.TemporaryDirectory() as temp:
            for extra in ("item.drop()", "permit.drop()"):
                invalid = Path(temp) / "used_again.kova"
                invalid.write_text(source.read_text().replace("assert(manager.join", extra + "\n    assert(manager.join"))
                self.invoke("check", invalid, error="E0208")
