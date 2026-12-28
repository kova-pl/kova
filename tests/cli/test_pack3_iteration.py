"""KOV-2105/2106: deterministic iteration-contract queries."""

from __future__ import annotations

import unittest

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pack3_harness import Pack3TestCase


SOURCE = """\
pub struct Cursor { remaining: i64 }
pub fn items() -> []i64 { return [1, 2, 3] }
"""


class IterationContractTests(Pack3TestCase):
    def test_slice_contract_is_deterministic(self):
        path = self.harness.write("main.kova", SOURCE)
        first = self.harness.run_json(["inspect-iteration", path, "--ty=[]i64", "--json"])
        second = self.harness.run_json(["inspect-iteration", path, "--ty=[]i64", "--json"])
        self.assertEqual(first, second)
        self.assertEqual(first["contract_kind"], "finite")
        self.assertEqual(first["item_type"], "i64")
        self.assertEqual(first["ownership_mode"], "view_borrow")

    def test_cursor_contract_reports_fallible(self):
        path = self.harness.write("main.kova", SOURCE + "pub fn rows() -> Result[i64, str] { return Ok(0) }\n")
        report = self.harness.run_json(["inspect-iteration", path, "--ty=Result[i64, str]", "--json"])
        self.assertEqual(report["contract_kind"], "cursor_fallible")

    def test_unknown_contract_is_structured_error(self):
        path = self.harness.write("main.kova", SOURCE)
        result = self.harness.run(["inspect-iteration", path, "--ty=does_not_exist", "--json"], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("contract", result.stdout + result.stderr)

    def test_nominal_struct_is_unclassified(self):
        path = self.harness.write("main.kova", SOURCE)
        result = self.harness.run(["inspect-iteration", path, "--ty=Cursor", "--json"], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cursor", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
