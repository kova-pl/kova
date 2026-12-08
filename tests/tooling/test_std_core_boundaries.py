"""Tests for the Core Std manifest and package boundary auditor."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_std_core_boundaries.py"
MANIFEST = ROOT / "contracts" / "std_core_manifest.json"


class StdCoreBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_manifest(self):
        target = self.fixture / "contracts" / "std_core_manifest.json"
        target.parent.mkdir(parents=True)
        target.write_text(MANIFEST.read_text(encoding="utf-8"), encoding="utf-8")

    def write(self, relative, source):
        path = self.fixture / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        return path

    def replace_manifest(self, update):
        path = self.fixture / "contracts" / "std_core_manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        update(manifest)
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def run_audit(self, *arguments):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.fixture), *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def audit_json(self):
        result = self.run_audit("--json")
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(
                f"audit did not emit valid JSON: {error}\n"
                f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
            )
        return result, report

    def assert_violation(self, report, kind):
        kinds = {violation["kind"] for violation in report["violations"]}
        self.assertIn(kind, kinds, report["violations"])

    def test_live_repository_passes_with_json_schema(self):
        live = subprocess.run(
            [sys.executable, str(SCRIPT), "--json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        report = json.loads(live.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["roots"]["runtime"], "rt")
        self.assertIn(report["roots"]["compiler"], {"compiler", "stage1"})
        self.assertGreaterEqual(report["inventory"]["top_level_packages"], 56)
        self.assertEqual(report["inventory"]["keel_files"]["std"], 224)
        self.assertEqual(report["inventory"]["keel_files"]["x"], 2)
        self.assertEqual(report["summary"], {"violations": 0, "warnings": 0})
        self.assertEqual(
            report["checks"]["package_cycles"]["actual"],
            [
                ["std.collections", "std.sync", "std.task"],
                ["std.config", "std.dotenv", "x.toml", "x.yaml"],
            ],
        )
        self.assertEqual(report["checks"]["compiler_boundary"]["x_imports"], [])
        self.assertEqual(report["checks"]["runtime_boundary"]["imports"], [])
        self.assertEqual(len(report["checks"]["internal_opaque"]["imports"]), 16)

    def test_synthetic_baseline_passes_and_compiler_rename_fallback(self):
        self.write_manifest()
        self.write("std/text/text.keel", "package std.text\n")
        self.write("std/mem/mem.keel", "package std.mem\n")
        self.write("x/yaml/yaml.keel", "package x.yaml\n")
        self.write("rt/boot.keel", "package rt\nimport rt.mem\n")
        self.write("stage1/main.keel", "package keelc\nimport std.text\n")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["compiler"], "stage1")

        (self.fixture / "stage1").rename(self.fixture / "compiler")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["compiler"], "compiler")

    def test_unclassified_package_fails_closed(self):
        self.write_manifest()
        self.write("std/text/text.keel", "package std.text\n")
        self.write("std/foo/foo.keel", "package std.foo\n")
        self.write("rt/boot.keel", "package rt\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assert_violation(report, "unclassified_package")
        self.assertEqual(report["checks"]["classification"]["unclassified"], ["std.foo"])

    def test_runtime_import_of_std_text_fails(self):
        self.write_manifest()
        self.write("std/text/text.keel", "package std.text\n")
        self.write("rt/boot.keel", "package rt\nimport std.text\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "runtime_std_import")
        self.assertEqual(
            report["checks"]["runtime_boundary"]["imports"],
            [{"path": "rt/boot.keel", "imported": "std.text"}],
        )

    def test_compiler_import_of_x_yaml_fails(self):
        self.write_manifest()
        self.write("std/text/text.keel", "package std.text\n")
        self.write("x/yaml/yaml.keel", "package x.yaml\n")
        self.write("compiler/main.keel", "package keelc\nimport x.yaml\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "compiler_x_import")
        self.assertEqual(
            report["checks"]["compiler_boundary"]["x_imports"],
            [{"path": "compiler/main.keel", "imported": "x.yaml"}],
        )

    def test_new_internal_opaque_import_fails(self):
        self.write_manifest()
        self.write("std/text/text.keel", "package std.text\n")
        self.write("std/foo/foo.keel", "package std.foo\nimport std.internal.opaque\n")
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "core",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "internal_opaque_import")
        self.assertEqual(
            report["checks"]["internal_opaque"]["imports"],
            [{"path": "std/foo/foo.keel", "package": "std.foo"}],
        )

    def test_new_scc_cycle_fails(self):
        self.write_manifest()
        self.write("std/foo/foo.keel", "package std.foo\nimport std.bar\n")
        self.write("std/bar/bar.keel", "package std.bar\nimport std.foo\n")
        self.write("rt/boot.keel", "package rt\n")

        def classify(manifest):
            for package in ("std.foo", "std.bar"):
                manifest["packages"][package] = {
                    "tier": "core",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                }

        self.replace_manifest(classify)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "new_scc_cycle")
        self.assertEqual(
            report["checks"]["package_cycles"]["new"], [["std.bar", "std.foo"]]
        )


if __name__ == "__main__":
    unittest.main()
