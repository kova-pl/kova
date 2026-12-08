#!/usr/bin/env python3
from __future__ import annotations
import pathlib, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

class TestExpR7T1SyntaxErgonomics(unittest.TestCase):
    def test_s01_to_s08_checker_and_mainline_anchors(self) -> None:
        src = (ROOT / "stage1/t1_syntax_contracts.keel").read_text(encoding="utf-8")
        self.assertNotIn("++", src)
        for code in ["E0971", "E0972", "E0973", "E0975", "E0976", "E0977"]:
            self.assertIn(code, src)
        self.assertTrue((ROOT / "tests/issues/bc04_numeric_test.keel").exists())
        self.assertTrue((ROOT / "tests/stage1_conformance/struct_field_defaults.keel").exists())
        self.assertTrue((ROOT / "tests/stage1_conformance/s1_pos_while_let.keel").exists())
        self.assertTrue((ROOT / "tests/stage1_conformance/s1_pos_postfix_try.keel").exists())

if __name__ == "__main__":
    unittest.main()
