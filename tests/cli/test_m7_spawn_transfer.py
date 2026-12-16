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
            return diagnostic
        return result.stdout

    def test_permit_moves_once(self):
        source = FIXTURES / "permit_drop.kova"
        self.assertEqual(self.invoke("run", source).splitlines(), ["run", "drop17"])
        with tempfile.TemporaryDirectory() as temp:
            for extra in ("item.drop()", "permit.drop()"):
                invalid = Path(temp) / "used_again.kova"
                invalid.write_text(source.read_text().replace("assert(manager.join", extra + "\n    assert(manager.join"))
                self.invoke("check", invalid, error="E0208")

    def test_ordinary_and_reserved_lifecycle(self):
        source = FIXTURES / "transfer.kova"
        self.assertEqual(self.invoke("run", source).splitlines(), [
            "drop 1", "drop 2", "drop 3", "drop 12", "drop 11", "drop 4", "permitted defer",
            "drop 5", "drop 6", "drop 7", "body defer",
            "drop 9", "drop 8", "drop 10",
        ] + [f"race {i}" for i in range(24)])

    def test_owned_submission_rejects_unproven_transfers(self):
        source = (FIXTURES / "transfer.kova").read_text()
        cases = [
            ("assert(match result", "full.drop()\n    assert(match result", "E0208"),
            ("full.drop()", "if full.id == 1 { return }\n        full.drop()", "E0709"),
            ("assert(children.spawn(move || {", "let scoped = ticket(11, false)\n        assert(children.spawn(move || { scoped.drop(); scoped.drop()", "E0208"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            for before, after, error in cases:
                invalid = Path(temp) / "unsafe_transfer.kova"
                self.assertIn(before, source)
                invalid.write_text(source.replace(before, after, 1))
                self.invoke("check", invalid, error=error)

    def test_missing_drop_has_one_diagnostic(self):
        diagnostic = self.invoke("check", FIXTURES / "missing_drop.kova", error="E0910")
        self.assertEqual(diagnostic.count("E0910"), 1, diagnostic)

    def test_direct_move_still_requires_send(self):
        self.invoke("check", FIXTURES / "not_send.kova", error="E0905")
