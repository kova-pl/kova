"""Regression test for bare imports in multi-file packages."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class SamePackageSiblingImportTests(unittest.TestCase):
    def test_bare_sibling_import_does_not_capture_workspace_package(self):
        compiler = Path(os.environ["KOVA_BIN"]).resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mod.kova").write_text(
                'Mod {name: "demo", version: "0.1.0"}\n', encoding="utf-8")
            (root / "resource.kova").write_text(
                "package demo\npub fn sibling_value() -> i64 { return 7 }\n", encoding="utf-8")
            (root / "x" / "ui").mkdir(parents=True)
            (root / "x" / "ui" / "resource.kova").write_text(
                "package x.ui.resource\npub fn sibling_value() -> i64 { return 9 }\n",
                encoding="utf-8")
            (root / "main.kova").write_text(
                "package demo\nimport resource.{sibling_value}\n"
                "fn main() -> i64 { return sibling_value() }\n", encoding="utf-8")
            result = subprocess.run(
                [str(compiler), "check", str(root / "main.kova")],
                cwd=root, capture_output=True, text=True, timeout=120,
                env={
                    **os.environ,
                    "KOVA_STD_DIR": str(Path(__file__).resolve().parents[2] / "std"),
                    "KEEL_STD_DIR": str(Path(__file__).resolve().parents[2] / "std"),
                    "KEEL_SOURCE_ROOT": str(Path(__file__).resolve().parents[2]),
                },
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
