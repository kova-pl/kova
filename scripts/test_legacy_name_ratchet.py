"""Regression tests for the zero legacy-name ratchet."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LEGACY = "ke" + "el"
SOURCE = ROOT / "scripts" / f"check_zero_{LEGACY}_ratchet.py"


class ZeroLegacyNameRatchetTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Ratchet Test")
        self.git("config", "user.email", "ratchet@example.invalid")

        scripts = self.root / "scripts"
        scripts.mkdir()
        self.script = scripts / SOURCE.name
        source = SOURCE.read_text(encoding="utf-8")
        ceiling = re.search(r"^CEILING = \d+$", source, re.MULTILINE)
        self.assertIsNotNone(ceiling)
        self.script.write_text(source.replace(ceiling.group(0), "CEILING = 2", 1),
                               encoding="utf-8")
        legacy = self.root / "legacy" / "legacy.txt"
        legacy.parent.mkdir()
        legacy.write_text("legacy\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.root, check=True,
                                capture_output=True, text=True)
        return result.stdout.strip()

    def run_update(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-B", str(self.script), "--update"],
                              cwd=self.root, capture_output=True, text=True)

    def assert_rejected(self, reason: str) -> None:
        before = self.script.read_text(encoding="utf-8")
        result = self.run_update()
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing --update", result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertIn("legacy/legacy.txt", result.stderr)
        self.assertEqual(before, self.script.read_text(encoding="utf-8"))

    def test_sparse_checkout_skip_worktree_is_rejected(self) -> None:
        self.git("sparse-checkout", "set", "--cone", "scripts")
        self.assertFalse((self.root / "legacy" / "legacy.txt").exists())
        self.assertIn("S legacy/legacy.txt", self.git("ls-files", "-v"))
        self.assert_rejected("skip-worktree: legacy/legacy.txt")

    def test_missing_tracked_file_is_rejected(self) -> None:
        (self.root / "legacy" / "legacy.txt").unlink()
        self.assert_rejected("missing from disk: legacy/legacy.txt")

    def test_tracked_file_replaced_by_directory_is_rejected(self) -> None:
        legacy = self.root / "legacy" / "legacy.txt"
        legacy.unlink()
        legacy.mkdir()
        self.assert_rejected("missing from disk: legacy/legacy.txt")


if __name__ == "__main__":
    unittest.main()
