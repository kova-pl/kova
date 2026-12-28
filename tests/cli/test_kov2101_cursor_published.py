"""Publish A, re-export through B and check C with no source dependencies."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures/kov2101"
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build-kov2101/kova")).resolve()


class Kov2101PublishedCursorTests(unittest.TestCase):
    @classmethod
    def invoke(cls, cwd, *args):
        return subprocess.run([BIN, *args], cwd=cwd, text=True, capture_output=True,
                              env=dict(os.environ, KOVA_STD_DIR=str(ROOT / "std")),
                              timeout=90)

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="kov2101-")
        cls.addClassCleanup(tmp.cleanup)
        a, b, cls.client = [Path(tmp.name) / x for x in "abc"]
        for directory in (a, b, cls.client):
            directory.mkdir()
        for src, cwd, dest in (("provider/cursor_api", a, b),
                               ("wrapper/cursor_wrap", b, cls.client)):
            path = shutil.copy(FIX / (src + ".kova"), cwd)
            result = cls.invoke(cwd, "check", Path(path).name, "--emit-bmeta")
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)
            Path(path).unlink()
            (dest / (Path(path).stem + ".bmeta")).write_text(result.stdout)
        shutil.copy(b / "cursor_api.bmeta", cls.client)

    def check(self, source, code=None, *args):
        (self.client / "main.kova").write_text(source)
        p = self.invoke(self.client, "check", "main.kova", "--json", *args)
        self.assertEqual(p.returncode, int(bool(code)), p.stdout + p.stderr)
        errors = [d for d in json.loads(p.stdout)["targets"][0]["diagnostics"]
                  if d["severity"] == "error"]
        self.assertEqual({d["code"] for d in errors}, {code} if code else set(), errors)
        return errors

    def fixture(self, name, code=None):
        return self.check((FIX / "clients" / (name + ".kova")).read_text(), code)

    def test_00_published_direct(self):
        self.fixture("current_row")

    def test_capture_manager(self):
        self.fixture("stale_capture", "E0712")

    def test_overwrite_err(self):
        self.fixture("overwrite_err", "E0712")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
