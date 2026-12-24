"""Check the full-bootstrap gate against the active CI workflows."""

import ast
import json
import re
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

try:
    import yaml
except ImportError:
    yaml = None


@unittest.skipUnless(yaml, "PyYAML is required to validate workflows")
class BootstrapGateTests(unittest.TestCase):
    def test_active_workflows_route_the_release_gate(self):
        ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        for job in ("macos-arm64-build", "windows-x64-tests"):
            steps = ci["jobs"][job]["steps"]
            step = next(s for s in steps if s.get("name") == "Test Stage-1, external std imports, and native libraries")
            self.assertIn("-LE release_bootstrap", step["run"])
        script = (ROOT / "scripts/run_ctest_shard.py").read_text()
        self.assertIn('"-LE", "release_bootstrap"', script)
        for workflow in ("_nightly-build.yml", "release.yml"):
            data = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
            gates = [step for job in data["jobs"].values() for step in job.get("steps", [])
                     if step.get("name") == "Full stage 2/3 bootstrap reproducibility"]
            self.assertEqual(len(gates), 3, workflow)
            for gate in gates:
                self.assertIn("-L release_bootstrap --no-tests=error", gate["run"])

    def test_memory_shards_cover_each_fixture_once(self):
        tree = ast.parse((ROOT / "tests/cli/test_compiler_and_lint_memory_budget.py").read_text())
        suite = next(node for node in tree.body if isinstance(node, ast.ClassDef)
                     and node.name == "CompilerAndLintMemoryBudgetTests")
        expected = {node.name for node in suite.body if isinstance(node, ast.FunctionDef)
                    and node.name.startswith("test_")}
        cmake = (ROOT / "cmake/KovaTestRegistration.cmake").read_text()
        section = cmake.split("# Each RSS fixture has its own compiler invocation budget.", 1)[1]
        section = section.split("set_tests_properties(kova_progressive_lint_phase2_cfg", 1)[0]
        listed = re.findall(r"\$\{_kova_memory_test_class\}\.(test_\w+)", section)
        cases, = re.findall(r"foreach\(_kova_memory_case IN ITEMS ([^)]+)\)", section)
        listed.extend("test_" + name for name in cases.split())
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(set(listed), expected)

    def test_release_bootstrap_tests_are_active_in_zerokir_ctests(self):
        reg = (ROOT / "cmake/KovaTestRegistration.cmake").read_text()
        suites = (ROOT / "cmake/KovaTestSuites.cmake").read_text()
        active_block = suites.split("set(_kova_zerokir_active_ctests", 1)[1].split(")", 1)[0]
        active = set(active_block.split())
        labeled = set(re.findall(
            r"set_tests_properties\(\s*(\S+)\s+PROPERTIES[^)]*LABELS[^)]*release_bootstrap",
            reg,
        ))
        self.assertTrue(labeled, "expected at least one release_bootstrap-labeled CTest")
        self.assertTrue(
            labeled.issubset(active),
            f"release_bootstrap CTests missing from _kova_zerokir_active_ctests: {sorted(labeled - active)}",
        )

    def test_cost_balanced_shard_excludes_release_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "CTestTestfile.cmake").write_text(
                'add_test(fast "ctest" --version)\n'
                'add_test(heavy "ctest" --version)\n'
                'set_tests_properties(heavy PROPERTIES LABELS release_bootstrap)\n')
            result = json.loads(subprocess.check_output(
                ["ctest", "--test-dir", str(root), "-LE", "release_bootstrap", "--show-only=json-v1"], text=True))
            self.assertEqual([t["name"] for t in result["tests"]], ["fast"])


if __name__ == "__main__":
    unittest.main()
