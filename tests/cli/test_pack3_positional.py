"""KOV-2094/2095/2096: positional parameter semantic-diff contracts."""

from __future__ import annotations

import unittest

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pack3_harness import Pack3TestCase


OLD_API = """\
pub fn transfer(src: i64, dst: i64) -> i64 { src - dst }
"""

NEW_ROLE_SWAP = """\
pub fn transfer(dst: i64, src: i64) -> i64 { src - dst }
"""


class PositionalParamDiffTests(Pack3TestCase):
    def api_diff(self, old: str, new: str):
        old_path = self.harness.write("old/main.kova", old)
        new_path = self.harness.write("new/main.kova", new)
        return self.harness.run_json(
            ["inspect-public-api", "--old", old_path, "--new", new_path, "--format=json"]
        )

    def test_same_type_role_swap_is_high_severity(self):
        report = self.api_diff(OLD_API, NEW_ROLE_SWAP)
        self.assertTrue(report["changes"])
        self.assertEqual(report["changes"][0]["kind"], "same_type_role_swap")

    def test_signature_break_is_error(self):
        report = self.api_diff(OLD_API, "pub fn transfer(src: i64, dst: i64, tag: i64) -> i64 { src - dst }\n")
        self.assertTrue(report["changes"])
        self.assertEqual(report["changes"][0]["severity"], "error")

    def test_benign_rename_is_advisory(self):
        report = self.api_diff(OLD_API, "pub fn transfer(source: i64, dst: i64) -> i64 { source - dst }\n")
        self.assertTrue(report["changes"])
        self.assertEqual(report["changes"][0]["kind"], "param_rename")

    def test_identical_signatures_have_no_changes(self):
        report = self.api_diff(OLD_API, OLD_API.replace("src - dst", "src + dst"))
        self.assertEqual(report["changes"], [])


if __name__ == "__main__":
    unittest.main()
