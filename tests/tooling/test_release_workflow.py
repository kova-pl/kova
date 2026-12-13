"""Release runner resource limits and dependency policy."""

from pathlib import Path
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipIf(yaml is None, "PyYAML is required to validate release workflow jobs")
class ReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(
            (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        )

    def step(self, job, name):
        return next(step for step in job["steps"] if step.get("name") == name)

    def test_linux_build_concurrency_is_bounded(self):
        job = self.workflow["jobs"]["linux"]
        self.assertEqual(job["env"]["KEEL_CGU_JOBS"], "1")
        build = self.step(job, "Configure and build")
        self.assertIn('cmake --build "$BUILD_DIR" --parallel 2', build["run"])

    def test_macos_cache_is_scoped_away_from_bootstrap(self):
        job = self.workflow["jobs"]["macos-arm64"]
        self.assertEqual(job["timeout-minutes"], 240)
        self.assertEqual(job["env"]["KEEL_CGU_JOBS"], "2")
        self.assertEqual(job["env"]["KOVA_CACHE_GC_INTERVAL_SECONDS"], "disabled")
        for scope in (self.workflow.get("env", {}), job["env"]):
            self.assertNotIn("KEEL_CGU_CACHE", scope)
            self.assertNotIn("KEEL_GLOBAL_CACHE_DIR", scope)
        expected = {
            "KEEL_GLOBAL_CACHE_DIR": "${{ runner.temp }}/kova-release-cas",
            "KEEL_CGU_CACHE": "1",
        }
        for name in ("Test the public Stage-1 compiler and native libraries",
                     "Verify public Stage-1 conformance"):
            self.assertEqual(self.step(job, name)["env"], expected)
        bootstrap = self.step(job, "Verify public compiler bootstrap fixed point")
        self.assertNotIn("KEEL_CGU_CACHE", bootstrap.get("env", {}))
        self.assertNotIn("KEEL_GLOBAL_CACHE_DIR", bootstrap.get("env", {}))

    def test_windows_allows_synchronization_api_set_but_bans_dynamic_crt(self):
        job = self.workflow["jobs"]["windows-x64"]
        script = self.step(job, "Verify static /MT CRT and zero third-party DLL imports")["run"]
        allowed = script.split("$allowed = @(", 1)[1].split(")", 1)[0]
        self.assertIn("'api-ms-win-core-synch-l1-2-0.dll'", allowed)
        self.assertIn("$dll -match '^(vcruntime|msvcp|msvcrt|ucrtbase|api-ms-win-crt)'", script)
        self.assertIn("$allowed -notcontains $dll", script)


if __name__ == "__main__":
    unittest.main()
