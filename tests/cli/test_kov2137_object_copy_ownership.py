"""KOV-2137 fixture-only ownership baseline test."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "tools/baselines/object-copy-ownership"
DEFAULT_KOVA = Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe")
BASELINE_COMMIT = "729c4aa8bc315dd7d6f0a166f6dbfbb56e74ac38"


class ObjectCopyOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.kova = Path(os.environ.get("KOVA_BIN", DEFAULT_KOVA))
        cls.result = subprocess.run(
            [sys.executable, "-B", str(PACKAGE / "run.py"), "--kovabin", str(cls.kova)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        cls.report = json.loads((PACKAGE / "report.json").read_text(encoding="utf-8"))

    def test_envelope(self):
        schema = json.loads((PACKAGE / "schema-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(set(self.report), set(schema["required"]))
        self.assertEqual(self.report["schema_version"], 1)
        self.assertEqual(self.report["artifact_id"], "object-copy-ownership")
        self.assertEqual(self.report["commit"], BASELINE_COMMIT)
        self.assertEqual(self.report["targets_checked"], ["native"])
        self.assertIsInstance(self.report["uncovered_items"], list)
        self.assertIn("Vec.clone copyability enforcement", self.report["uncovered_items"])

    def test_required_cases(self):
        names = {row["case"] for row in self.report["records"]}
        self.assertEqual(
            names,
            {
                "small_value_int",
                "fixed_array_1mib",
                "unique_field",
                "drop_type",
                "option_result",
                "shared_exclusive_view",
                "view_exclusive_mismatch",
                "vec_int_clone",
                "vec_file_clone",
                "nested_vec_clone",
                "map_move",
                "set_move",
                "shell_16b_identical_capabilities",
                "shell_32b_identical_capabilities",
            },
        )

    def test_all_rows_honestly_pass(self):
        self.assertEqual(len(self.report["records"]), 14)
        for row in self.report["records"]:
            with self.subTest(case=row["case"]):
                self.assertIs(row["passed"], True, row)
                self.assertIn("source_after_assignment", row)
                self.assertIn("clone_allowed", row)
                self.assertIn("owner_after_failure", row)
                self.assertIn("drop_sequence", row)
                self.assertIn("observed", row)
                self.assertIn("check_rc", row["observed"])
                self.assertIn("run_rc", row["observed"])
        self.assertEqual(self.result.returncode, 0, self.result.stderr + self.result.stdout)

    def test_clone_boundary_is_observed_not_invented(self):
        rows = {row["case"]: row for row in self.report["records"]}
        self.assertIs(rows["vec_int_clone"]["clone_allowed"], True)
        self.assertIs(rows["vec_file_clone"]["clone_allowed"], True)
        self.assertEqual(rows["vec_file_clone"]["observed"]["check_rc"], 0)
        self.assertIsNone(rows["vec_file_clone"]["observed"]["run_rc"])
        self.assertEqual(rows["unique_field"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["map_move"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["set_move"]["observed"]["diagnostics"][0]["code"], "E0208")
        self.assertEqual(rows["drop_type"]["observed"]["stdout"], "moved\ndrop5\ndone\n")
        self.assertEqual(
            rows["shell_16b_identical_capabilities"]["observed"]["stdout"],
            "size 16\ndrop1\n",
        )
        self.assertEqual(
            rows["shell_32b_identical_capabilities"]["observed"]["stdout"],
            "size 32\ndrop2\n",
        )

    def test_zero_conflict_markers_and_no_production_edits(self):
        diff = subprocess.check_output(
            ["git", "diff", "--name-only", "origin/main...HEAD"], cwd=ROOT, text=True
        ).splitlines()
        self.assertFalse(
            [path for path in diff if path.startswith(("compiler/", "std/", "runtime/"))],
            diff,
        )
        for path in diff:
            text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("<" * 7, text, path)
            self.assertNotIn(">" * 7, text, path)
            self.assertNotIn("=" * 7, text, path)


if __name__ == "__main__":
    unittest.main()
