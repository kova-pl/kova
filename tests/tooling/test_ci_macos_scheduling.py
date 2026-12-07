"""Structural invariants for the macOS CI scheduling pilot."""
from __future__ import annotations

from pathlib import Path
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


def load_workflow(name: str):
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow jobs")
class CiWorkflowSchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text, cls.workflow = load_workflow("ci.yml")
        cls.jobs = cls.workflow["jobs"]

    def test_prebuilt_suites_only_targets_ubuntu(self):
        prebuilt = self.jobs["prebuilt-suites"]
        self.assertIsNone(prebuilt.get("name"))
        self.assertEqual(prebuilt["strategy"]["matrix"]["runner"], ["ubuntu-24.04"])
        self.assertNotIn("macos-15", self.text.split("  prebuilt-suites:\n", 1)[1]
                         .split("\n  linux-x64-build:\n", 1)[0])

    def test_macos_build_folds_prebuilt_smoke_suite_before_expensive_steps(self):
        steps = self.jobs["macos-arm64-build"]["steps"]
        names = [step.get("name") for step in steps]
        smoke = steps[names.index("Run prebuilt compiler smoke suites")]
        prebuilt_smoke = next(
            step for step in self.jobs["prebuilt-suites"]["steps"]
            if step.get("name") == "Run prebuilt compiler smoke suites"
        )
        self.assertEqual(smoke, prebuilt_smoke)
        self.assertEqual(smoke["if"], "steps.prebuilt.outcome == 'success'")
        self.assertNotIn("continue-on-error", smoke)
        self.assertLess(names.index("Install prebuilt Kova"), names.index(smoke["name"]))
        self.assertLess(names.index("Locate the prebuilt SDK"), names.index(smoke["name"]))
        self.assertLess(names.index(smoke["name"]), names.index("Install build tools and LLVM"))
        self.assertLess(names.index(smoke["name"]), names.index("Configure and build"))
        self.assertEqual(names.count("Run prebuilt compiler smoke suites"), 1)

    def test_macos_required_gate_waits_for_build_job(self):
        gate = self.jobs["macos-arm64"]
        self.assertIn("macos-arm64-build", gate["needs"])
        self.assertEqual(gate.get("name", "macos-arm64"), "macos-arm64")


if __name__ == "__main__":
    unittest.main()
