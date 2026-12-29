"""File-based builds must honor the declaring manifest, with or without a lock."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class Dependencies(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8", newline="\n")

    def package(self, name, fields="", source=""):
        self.write(f"{name}/mod.kova", f'Mod {{ name: "{name}", version: "0.1.0", {fields} }}')
        if source:
            self.write(f"{name}/src/lib.kova", f"package {name}\n{source}")

    def kova(self, *args, error=None):
        result = subprocess.run(
            [os.environ["KOVA_BIN"], *args], cwd=self.root / "app", timeout=300,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stdout)
        else:
            self.assertGreater(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stdout)

    def test_importer_aliases(self):
        self.package("leaf", source="pub fn leaf_value() -> i64 { return 7 }")
        self.package("middle", 'deps: { local: { package: "leaf", path: "../leaf" } }',
                     "import local.{leaf_value}\npub fn via_middle() -> i64 { return leaf_value() }")
        self.package("app", 'deps: { local: { package: "middle", path: "../middle" } }')
        self.write("app/ok.kova", "import local.{via_middle}\n@test\n"
                   "fn test_alias() -> void { assert(via_middle() == 7) }")
        self.write("app/leak.kova", "import local.{via_middle}\nimport leaf.{leaf_value}\n@test\n"
                   "fn test_leak() -> void { assert(via_middle() == leaf_value()) }")
        for locked in (False, True):
            if locked:
                self.kova("fetch")
            self.kova("test", "ok.kova")
            self.kova("test", "leak.kova", error="cannot resolve imported module `leaf`")


if __name__ == "__main__":
    unittest.main()
