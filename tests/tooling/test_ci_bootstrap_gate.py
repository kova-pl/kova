"""Check the full-bootstrap gate against the active CI workflows."""

import importlib.util
import json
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
