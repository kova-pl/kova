"""Tests for the stage1 acyclicity, facade, and layering boundary audit."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_stage1_boundaries.py"
REPORT_KEYS = {
    "ok",
    "stage1_modules",
    "stage1_edges",
    "facades",
    "cycles",
    "facade_inversions",
    "layering_violations",
}
REQUIRED_FACADES = {
    "bmeta",
    "state",
    "driver_doc",
    "host_artifact_cache",
    "host_debug_decode",
    "host_frontend_cache",
    "host_project_build",
    "llvm_ir_analysis",
    "llvm_kir_parse",
    "host_wasm_split",
    "comptime_vm",
    "diagnostics/incident_bundle",
    "diagnostics/incident_trigger_model",
}


class Stage1BoundaryTests(unittest.TestCase):
    def run_audit(self, root, *, json_output=True):
        command = [sys.executable, str(SCRIPT), "--root", str(root)]
        if json_output:
            command.append("--json")
        return subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def audit_json(self, root):
        result = self.run_audit(root)
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(
                f"audit did not emit valid JSON: {error}\n"
                f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
            )
        return result, report

    def write_module(self, root, relative, source):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def temporary_repo(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_live_repository_passes(self):
        plain = self.run_audit(ROOT, json_output=False)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)

        result, report = self.audit_json(ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertGreater(report["stage1_modules"], 0)
        self.assertGreater(report["stage1_edges"], 0)
        self.assertEqual(report["cycles"], [])
        self.assertEqual(report["facade_inversions"], [])
        self.assertEqual(report["layering_violations"], [])
        missing = REQUIRED_FACADES - set(report["facades"])
        self.assertEqual(missing, set(), f"missing detected facades: {sorted(missing)}")

    def test_two_and_three_node_cycles(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/cycle_two_a.keel",
            '// import cycle_two_ignored\nimport cycle_two_b\n',
        )
        self.write_module(root, "stage1/cycle_two_b.keel", "import stage1.cycle_two_a\n")
        self.write_module(root, "stage1/cycle_three_a.keel", "import cycle_three_b\n")
        self.write_module(root, "stage1/cycle_three_b.keel", "import cycle_three_c\n")
        self.write_module(root, "stage1/cycle_three_c.keel", "import stage1.cycle_three_a\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        paths = {tuple(cycle["path"]) for cycle in report["cycles"]}
        self.assertIn(("cycle_two_a", "cycle_two_b", "cycle_two_a"), paths)
        self.assertIn(
            ("cycle_three_a", "cycle_three_b", "cycle_three_c", "cycle_three_a"),
            paths,
        )

    def test_direct_and_transitive_facade_inversions(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/foo.keel", "import foo_sub\nimport foo_a\n")
        self.write_module(root, "stage1/foo_sub.keel", "import foo\n")
        self.write_module(root, "stage1/foo_a.keel", "import helper\n")
        self.write_module(root, "stage1/helper.keel", "import foo\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        inversions = {
            (item["facade"], item["child"], tuple(item["path"]))
            for item in report["facade_inversions"]
        }
        self.assertIn(("foo", "foo_sub", ("foo_sub", "foo")), inversions)
        self.assertIn(("foo", "foo_a", ("foo_a", "helper", "foo")), inversions)

    def test_peeled_facade_rejects_child_back_import(self):
        parser_source = (
            "import parser_core\n"
            "import parser_helper\n"
            "\n"
            "fn parse() -> i64 { return 0 }\n"
        )
        with self.subTest("clean"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/parser.keel", parser_source)
            self.write_module(
                root,
                "stage1/parser_core.keel",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/parser_helper.keel",
                "fn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("parser", report["facades"])
            self.assertEqual(report["facade_inversions"], [])

        with self.subTest("inverted"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/parser.keel", parser_source)
            self.write_module(
                root,
                "stage1/parser_core.keel",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/parser_helper.keel",
                "import parser\nfn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 1)
            self.assertIn(
                {
                    "facade": "parser",
                    "child": "parser_helper",
                    "path": ["parser_helper", "parser"],
                },
                report["facade_inversions"],
            )

    def test_repository_layering_violations(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/compiler.keel", "fn compile() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/parser.keel", "fn parse() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/use_parser.keel", "import parser\n")
        self.write_module(
            root,
            "std/clean.keel",
            '// import rt.mem\nfn clean() { let text = "import stage1.compiler" }\n',
        )
        self.write_module(root, "std/uses_rt.keel", "import rt.mem\n")
        self.write_module(root, "std/uses_stage1.keel", "import stage1.compiler\n")
        self.write_module(root, "rt/uses_rt.keel", "import rt.mem\n")
        self.write_module(root, "rt/uses_stage1.keel", "import stage1.compiler\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        violations = {
            (item["layer"], item["module"], item["import"])
            for item in report["layering_violations"]
        }
        self.assertEqual(
            violations,
            {
                ("std", "std/uses_rt.keel", "rt.mem"),
                ("std", "std/uses_stage1.keel", "stage1.compiler"),
                ("rt", "rt/uses_stage1.keel", "stage1.compiler"),
            },
        )

    def test_json_report_schema(self):
        result, report = self.audit_json(ROOT)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertIsInstance(report["ok"], bool)
        self.assertIsInstance(report["stage1_modules"], int)
        self.assertIsInstance(report["stage1_edges"], int)
        self.assertIsInstance(report["facades"], list)
        self.assertIsInstance(report["cycles"], list)
        self.assertIsInstance(report["facade_inversions"], list)
        self.assertIsInstance(report["layering_violations"], list)


if __name__ == "__main__":
    unittest.main()
