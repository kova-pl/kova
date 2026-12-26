"""Pin numeric-boundaries records and verify the real-repository envelope."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "tools" / "baselines" / "numeric-boundaries" / "run.py"
SCHEMA = ROOT / "tools" / "baselines" / "numeric-boundaries" / "schema-v1.json"
FIXTURES = Path(__file__).with_name("fixtures")
EXPECTED = Path(__file__).with_name("expected-sites.json")


class NumericBoundaryTests(unittest.TestCase):
    def run_tool(self, repo: Path, output: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOL), "--repo-root", str(repo), "--output-dir", str(output), *extra],
            capture_output=True,
            text=True,
            check=False,
        )

    def load(self, output: Path) -> dict:
        return json.loads((output / "numeric-boundaries.v1.json").read_text(encoding="utf-8"))

    def test_fixture_records_are_pinned_exactly(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            result = self.run_tool(FIXTURES, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = self.load(output)
            expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
            self.assertEqual(len(report["records"]), len(expected["records"]))
            for wanted in expected["records"]:
                record = next(
                    (item for item in report["records"] if item["id"] == wanted["id"]),
                    None,
                )
                self.assertIsNotNone(record, wanted)
                for key in ("symbol", "site_kind", "category", "resolution", "loop_context"):
                    self.assertEqual(record[key], wanted[key], (wanted["id"], key))
                self.assertEqual(record["evidence"]["path"], wanted["path"])
                self.assertEqual(record["evidence"]["line"], wanted["line"])
                self.assertEqual(record["enclosing_declaration"], wanted["enclosing"])
            shadow_records = [
                record for record in report["records"]
                if record["evidence"]["path"] == "std/vec_shadow.kova"
                and record["site_kind"] == "call"
            ]
            self.assertTrue(shadow_records)
            self.assertTrue(all(record["resolution"] == "unresolved" for record in shadow_records))
            self.assertTrue(all(record["category"] == "unknown" for record in shadow_records))
            aliases = [
                record for record in report["records"]
                if record["resolution"] == "aliased" and record["symbol"] == "Vec"
            ]
            self.assertEqual(len(aliases), 4)
            loops = [
                record for record in report["records"]
                if record["evidence"]["path"] == "std/loop_scopes.kova"
            ]
            self.assertEqual(
                {record["loop_context"] for record in loops},
                {"none", "in_loop"},
            )
            self.assertIn(
                "in_loop",
                {
                    record["loop_context"]
                    for record in report["records"]
                    if record["evidence"]["path"] == "std/vec_alias.kova"
                },
            )

    def test_missing_goosedb_is_non_fatal_and_mandatory_roots_are_fatal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            for name in ("std", "compiler", "runtime"):
                (root / name).mkdir()
                (root / name / "empty.kova").write_text("package fixture\n", encoding="utf-8")
            output = Path(temporary) / "out"
            result = self.run_tool(root, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = self.load(output)
            self.assertIn(
                {"target_id": "goosedb", "item_id": "checkout", "reason_code": "missing_checkout"},
                [
                    {key: item[key] for key in ("target_id", "item_id", "reason_code")}
                    for item in report["uncovered_items"]
                ],
            )
            (root / "runtime").rename(root / "runtime-missing")
            result = self.run_tool(root, output)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mandatory", result.stderr)

    def test_real_repository_is_nonempty_conforming_and_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            start = time.perf_counter()
            result = self.run_tool(ROOT, output)
            elapsed = time.perf_counter() - start
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(elapsed, 5.0, f"scanner took {elapsed:.3f}s")
            report = self.load(output)
            self.assertEqual(report["schema_version"], 1)
            self.assertEqual(report["artifact_id"], "numeric-boundaries")
            self.assertEqual(
                [target["target_id"] for target in report["targets_checked"]],
                ["compiler", "goosedb", "runtime", "std"],
            )
            self.assertEqual(
                next(target for target in report["targets_checked"] if target["target_id"] == "goosedb")["status"],
                "unavailable",
            )
            self.assertIn("missing_checkout", {item["reason_code"] for item in report["uncovered_items"]})
            self.assertGreater(report["summary"]["static_sites"]["overall"], 0)
            self.assertGreater(report["summary"]["in_loop_sites"]["overall"], 0)
            for target_id in ("std", "compiler", "runtime"):
                self.assertTrue(
                    [record for record in report["records"] if record["evidence"]["target_id"] == target_id],
                    target_id,
                )
            schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
            self.assertEqual(schema["title"], "numeric-boundaries.v1")
            self.assertEqual(set(report), set(schema["required"]))
            self.assertEqual(
                report,
                json.loads((output / "numeric-boundaries.v1.json").read_text(encoding="utf-8")),
            )

    def test_line_only_edits_do_not_change_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            for name in ("std", "compiler", "runtime"):
                (root / name).mkdir()
            source = root / "std" / "line.kova"
            source.write_text(
                "package fixture\nfn f() {\n let v = Vec[i64].with_capacity(1)\n v.len()\n}\n",
                encoding="utf-8",
            )
            (root / "compiler" / "empty.kova").write_text("package fixture\n", encoding="utf-8")
            (root / "runtime" / "empty.kova").write_text("package fixture\n", encoding="utf-8")
            output = Path(temporary) / "one"
            result = self.run_tool(root, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            before = self.load(output)
            source.write_text(
                "package fixture\n\n\nfn f() {\n    let v = Vec[i64].with_capacity(1)\n    v.len()\n}\n",
                encoding="utf-8",
            )
            output = Path(temporary) / "two"
            result = self.run_tool(root, output)
            self.assertEqual(result.returncode, 0, result.stderr)
            after = self.load(output)
            self.assertEqual(
                {record["id"] for record in before["records"]},
                {record["id"] for record in after["records"]},
            )


if __name__ == "__main__":
    unittest.main()
