"""Release runner resource limits and dependency policy."""

from pathlib import Path
import re
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[2]


def workflow_scopes(text):
    """Read only the job, step and env blocks used below on hosts without PyYAML."""
    def env(block, indent):
        match = re.search(rf"^{indent}env:\n((?:{indent}  .+\n?)+)", block, re.M)
        if not match:
            return {}
        return {key.strip(): value.strip().strip("'\"")
                for key, value in (line.split(":", 1) for line in match[1].splitlines())}

    jobs = {}
    for name in ("linux", "macos-arm64", "windows-x64"):
        block = text.split(f"\n  {name}:\n", 1)[1]
        block = re.split(r"^  \S", block, maxsplit=1, flags=re.M)[0]
        timeout = re.search(r"^    timeout-minutes: (\d+)$", block, re.M)
        steps = []
        for step in re.split(r"^      - ", block, flags=re.M)[1:]:
            if step.startswith("name: "):
                title, _, body = step.partition("\n")
                steps.append({"name": title[6:], "env": env(body, "        "),
                              "run": body.partition("        run: ")[2]})
        jobs[name] = {"env": env(block, "    "), "steps": steps,
                      "timeout-minutes": int(timeout[1]) if timeout else None}
    return {"env": env(text, ""), "jobs": jobs}


class ReleaseWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(text) if yaml else workflow_scopes(text)

    def step(self, job, name):
        return next(step for step in job["steps"] if step.get("name") == name)

    def test_linux_build_concurrency_is_bounded(self):
        job = self.workflow["jobs"]["linux"]
        self.assertEqual(job["env"]["KEEL_CGU_JOBS"], "1")
        build = self.step(job, "Configure and build")
        self.assertIn('cmake --build "$BUILD_DIR" --parallel 2', build["run"])

    def test_linux_test_workers_and_cache_are_scoped_away_from_bootstrap(self):
        job = self.workflow["jobs"]["linux"]
        tests = self.step(job, "Test the public Stage-1 compiler and native libraries")
        self.assertIn('--parallel 2 -LE release_bootstrap --output-on-failure', tests["run"])
        self.assertEqual(tests["env"], {"KEEL_CGU_JOBS": "2", "KEEL_CGU_CACHE": "1"})
        self.assertNotIn("KEEL_CGU_CACHE", job["env"])
        for name in ("Full stage 2/3 bootstrap reproducibility", "Verify public compiler bootstrap fixed point"):
            env = self.step(job, name).get("env", {})
            self.assertNotIn("KEEL_CGU_CACHE", env)
            self.assertNotIn("KEEL_CGU_JOBS", env)

    def test_linux_and_windows_job_timeouts(self):
        for name in ("linux", "windows-x64"):
            with self.subTest(job=name):
                self.assertEqual(self.workflow["jobs"][name]["timeout-minutes"], 240)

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

    def test_macos_test_concurrency_and_compiler_stack(self):
        job = self.workflow["jobs"]["macos-arm64"]
        tests = self.step(job, "Test the public Stage-1 compiler and native libraries")
        self.assertIn('ctest --test-dir "$BUILD_DIR" --parallel 2 -LE release_bootstrap --output-on-failure', tests["run"])
        bootstrap = self.step(job, "Full stage 2/3 bootstrap reproducibility")
        self.assertIn('-L release_bootstrap --no-tests=error', bootstrap["run"])
        audit = self.step(job, "Verify zero external dylibs on macOS")["run"]
        self.assertIn('stacksize=$(otool -l "$BUILD_DIR/kova"', audit)
        self.assertIn('$2 == "LC_MAIN"', audit)
        self.assertIn('main && $1 == "stacksize"', audit)
        self.assertIn('test "$stacksize" -ge 33554432', audit)

    def test_windows_allows_synchronization_api_set_but_bans_dynamic_crt(self):
        job = self.workflow["jobs"]["windows-x64"]
        script = self.step(job, "Verify static /MT CRT and zero third-party DLL imports")["run"]
        allowed = script.split("$allowed = @(", 1)[1].split(")", 1)[0]
        self.assertIn("'api-ms-win-core-synch-l1-2-0.dll'", allowed)
        self.assertIn("$dll -match '^(vcruntime|msvcp|msvcrt|ucrtbase|api-ms-win-crt)'", script)
        self.assertIn("$allowed -notcontains $dll", script)


if __name__ == "__main__":
    unittest.main()
