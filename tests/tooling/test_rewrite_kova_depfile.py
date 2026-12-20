"""Regression tests for staged exact-depfile rewriting."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "cmake" / "rewrite_kova_depfile.py"
HARNESS = ROOT / "tests" / "stage_stage1_test_harness.py"
CMAKE = ROOT / "CMakeLists.txt"
FIXTURES = (
    ROOT / "tests" / "stage1_conformance" / "stage1_test_harness.kova",
    ROOT / "tests" / "stage1_conformance" / "kir_post_emit_verify_test.kova",
    ROOT / "tests" / "stage1_conformance" / "diag_type_name_stdin_test.kova",
    ROOT / "tests" / "migrated_l3" / "cgu_codegen_probe.kova",
)


class RewriteKovaDepfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "test_rewrite_kova_depfile", SOURCE
        )
        cls.subject = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.subject)

    def setUp(self):
        self.work = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="depfile "))
        )

    def test_staged_fixtures_and_compiler_sources_resolve_to_checkout(self):
        staged = (self.work / "sources").resolve()
        depfile = self.work / "app.d"
        output = self.work / "app"
        staged_inputs = [
            staged / "compiler" / fixture.name for fixture in FIXTURES
        ]
        staged_inputs += [
            staged / "compiler" / "loader.kova",
            staged / "compiler" / "diagnostics" / "diagnostic_playbook.kova",
            staged / "runtime" / "sync" / "wait_core_exports.kova",
            staged / "std" / "mem" / "mem.kova",
            ROOT / "runtime" / "sync" / "wait_core_exports.kova",
            ROOT / "std" / "mem" / "mem.kova",
            ROOT / "core" / "obs" / "task_context.kova",
        ]
        inputs = " ".join(self.subject.escape_path(path) for path in staged_inputs)
        depfile.write_text(f"{output}: {inputs}\n", encoding="utf-8")

        self.subject.rewrite_depfile(depfile, output, staged=staged, fixtures=FIXTURES)

        rule = depfile.read_text(encoding="utf-8")
        prerequisites = set(self.subject.PREREQUISITE.findall(rule.partition(": ")[2]))
        checkout = self.subject.escape_path(ROOT) + "/"
        self.assertNotIn(
            checkout + self.subject.escape_path(Path("stage1")) + "/",
            prerequisites,
            "staged stage1/ paths must not leak into checkout prerequisites",
        )
        for fixture in FIXTURES:
            self.assertIn(self.subject.escape_path(fixture), prerequisites)
            self.assertTrue(fixture.is_file(), fixture)
        for expected in (
            "compiler/loader.kova",
            "compiler/diagnostics/diagnostic_playbook.kova",
            "runtime/sync/wait_core_exports.kova",
            "std/mem/mem.kova",
            "core/obs/task_context.kova",
        ):
            target = Path(ROOT / expected).resolve()
            self.assertTrue(target.is_file(), target)
            self.assertIn(checkout + expected, prerequisites)
        self.assertFalse(
            any(path.startswith(checkout + "stage1/") for path in prerequisites)
        )
        for prerequisite in prerequisites:
            self.assertTrue(prerequisite.startswith(checkout), prerequisite)
            target = Path(re.sub(r"\\(.)", r"\1", prerequisite))
            self.assertTrue(target.is_file(), target)

    def test_checkout_imports_stage_only_entries_and_preserve_local_fixtures(self):
        staged = self.work / "sources"
        # Re-staging must remove stale copies from an earlier full distribution.
        (staged / "std").mkdir(parents=True)
        # Exercise a dotted selective import independently of whichever
        # modules the production harness currently uses.
        probe = self.work / "nested_import.kova"
        probe.write_text("package kova_stage1\nimport opt.input_discovery_index.{InputFileStamp}\n")
        fixtures = (*FIXTURES, probe)
        subprocess.run(
            [sys.executable, "-B", HARNESS, "--checkout-imports", staged, *fixtures],
            check=True, capture_output=True, text=True, timeout=300,
        )
        sources = staged / "compiler"
        self.assertEqual(list(staged.iterdir()), [sources])
        self.assertEqual({path.name for path in sources.iterdir()},
                         {"kova_s1.kova", *(fixture.name for fixture in fixtures)})
        compiler = (sources / "kova_s1.kova").read_text(encoding="utf-8")
        self.assertNotIn("\nfn main() -> i64 {", compiler)
        self.assertIn("import stage1.kova_s1_frontend\n", compiler)
        self.assertIn("import stage1.build_cas\n", compiler)
        self.assertIn("import rt.sync.wait_core_exports\n", compiler)
        harness = (sources / FIXTURES[0].name).read_text(encoding="utf-8")
        self.assertIn("import kova_s1\n", harness)
        self.assertIn("import cgu_codegen_probe\n", harness)
        self.assertIn("import stage1.opt.input_discovery_index.{InputFileStamp}",
                      (sources / probe.name).read_text(encoding="utf-8"))
        self.assertFalse(compiler.rstrip().splitlines()[-1].startswith("@"))
        self.assertIn("import std.collections.{HashMap, Vec}", harness)
        self.assertIn("\nfn main() -> i64 {", (ROOT / "compiler/kova_s1.kova").read_text(encoding="utf-8"))

    def test_harness_and_cmake_stage_the_compiler_tree(self):
        harness = HARNESS.read_text(encoding="utf-8")
        cmake = CMAKE.read_text(encoding="utf-8")
        self.assertIn('shutil.copytree(ROOT / "compiler", root / "compiler")', harness)
        self.assertIn('for tree in ("std", "runtime", "x", "core")', harness)
        self.assertIn('sources = root / "compiler"', harness)
        self.assertIn(
            '"${_keel_stage1_test_sources}/compiler/${_keel_stage1_harness_name}"',
            cmake,
        )
        self.assertNotIn(
            '"${_keel_stage1_test_sources}/stage1/stage1_test_harness.kova"',
            cmake,
        )


if __name__ == "__main__":
    unittest.main()
