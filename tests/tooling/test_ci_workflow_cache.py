"""Verify the cache wiring and fresh bootstrap gates in GitHub Actions."""

from pathlib import Path
import unittest

try:
    import yaml
except ImportError:
    yaml = None


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
WINDOWS_LLVM_KEY = "windows-2022-x64-llvm-23.1.6-prebuilt-mt-v1"
CACHE_DIR = "${{ runner.temp }}/kova-ci-cache"
CAS_DIR = "${{ runner.temp }}/kova-ci-cas"
OBJECT_DIR = "${{ runner.temp }}/kova-ci-objects"


def load_workflow(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow aliases and jobs")
class WorkflowCacheTests(unittest.TestCase):
    def test_all_workflows_parse(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(workflow=path.name):
                self.assertIsInstance(load_workflow(path)["jobs"], dict)

    def assert_cache_layers(self, steps, layers):
        by_id = {step["id"]: step for step in steps if "id" in step}
        build = next(step for step in steps if step.get("name") == "Configure and build")
        test = next(step for step in steps if step.get("run", "").startswith("ctest "))
        keys = by_id["cache-keys"]
        self.assertIn('ci_cache_helper.py keys --os "$CACHE_OS" --arch "$CACHE_ARCH"', keys["run"])
        self.assertIn("--build-type Release --github-output", keys["run"])
        self.assertIn("runner.os == 'Windows' && 'python' || 'python3'", keys["run"])
        self.assertEqual(keys["env"]["KEEL_GLOBAL_CACHE_DIR"], CAS_DIR)
        self.assertEqual(keys["env"]["KEEL_BRIDGE_WORKER_CACHE_DIR"],
                         "${{ runner.temp }}/kova-ci-bridge-workers")
        self.assertIn("KEEL_GLOBAL_CACHE_DIR=%s", keys["run"])
        self.assertIn("KEEL_BRIDGE_WORKER_CACHE_DIR=%s", keys["run"])
        self.assertIn("KEEL_CGU_CACHE=1", keys["run"])
        self.assertIn("$GITHUB_ENV", keys["run"])

        for layer in layers:
            with self.subTest(layer=layer):
                restore = by_id[f"cache-{layer}"]
                verify = by_id[f"restore-{layer}"]
                stage = by_id[f"stage-{layer}"]
                path = f"{CACHE_DIR}/{layer}"
                self.assertEqual(restore["uses"], "actions/cache/restore@v5")
                self.assertEqual(restore["with"]["path"], path)
                key = restore["with"]["key"]
                self.assertIn(f"steps.cache-keys.outputs.{layer}_action_key", key)
                self.assertIn("steps.cache-keys.outputs.native_inputs", key)
                self.assertIn(f"ci_cache_helper.py restore --layer {layer}", verify["run"])
                self.assertIn("--github-output", verify["run"])
                self.assertEqual(verify["env"]["CACHE_KEY"], key)
                self.assertIn(f"ci_cache_helper.py stage --layer {layer}", stage["run"])
                self.assertEqual(stage["env"]["CACHE_KEY"], key)
                self.assertEqual(stage["if"], f"steps.restore-{layer}.outputs.hit != 'true'")
                self.assertLess(steps.index(keys), steps.index(restore))
                self.assertLess(steps.index(restore), steps.index(verify))
                self.assertLess(steps.index(verify), steps.index(build))
                self.assertLess(steps.index(build), steps.index(stage))
                save = self.assert_cache_save(steps, path, key, stage)
                if layer == "compiler":
                    self.assertLess(steps.index(test), steps.index(stage))
                else:
                    self.assertLess(steps.index(save), steps.index(test))

        cas = by_id["cache-cas"]
        self.assertEqual(cas["uses"], "actions/cache/restore@v5")
        self.assertEqual(cas["with"], {
            "path": CAS_DIR,
            "key": "${{ steps.cache-keys.outputs.cas_action_key }}",
            "restore-keys": "${{ steps.cache-keys.outputs.cas_restore_prefix }}",
        })
        self.assertLess(steps.index(cas), steps.index(build))
        prune = by_id["prune-cas"]
        self.assertIn('ci_cache_helper.py prune-cas --cas-dir "$KEEL_GLOBAL_CACHE_DIR" --max-mb 480',
                      prune["run"])
        self.assertEqual(prune["if"], "steps.cache-cas.outputs.cache-hit != 'true'")
        self.assertLess(steps.index(test), steps.index(prune))
        self.assert_cache_save(steps, CAS_DIR, cas["with"]["key"], prune)

    def assert_cache_save(self, steps, path, key, preparer):
        save = next(step for step in steps if step.get("uses") == "actions/cache/save@v5"
                    and step["with"]["path"] == path)
        self.assertEqual(save["with"]["key"], key)
        self.assertEqual(save["if"], f"steps.{preparer['id']}.outcome == 'success'")
        self.assertIs(save["continue-on-error"], True)
        self.assertLess(steps.index(preparer), steps.index(save))
        return save

    def assert_windows_sdk_key(self, workflow):
        steps = workflow["jobs"]["windows-x64"]["steps"]
        sdk = next(step for step in steps if step.get("id") == "llvm-cache")
        self.assertEqual(sdk["uses"], "actions/cache/restore@v5")
        self.assertEqual(sdk["with"]["key"], WINDOWS_LLVM_KEY)

    def test_native_object_caches_roll_across_revisions(self):
        prefix = "${{ steps.cache-keys.outputs.object_restore_prefix }}"
        for workflow, linux in (("ci", "linux-x64"), ("nightly", "linux")):
            jobs = load_workflow(WORKFLOWS / f"{workflow}.yml")["jobs"]
            for platform in (linux, "macos-arm64", "windows-x64"):
                with self.subTest(workflow=workflow, platform=platform):
                    steps = jobs[platform]["steps"]
                    launcher = "sccache" if platform == "windows-x64" else "ccache"
                    cache = next(s for s in steps if s.get("name") == "Restore the C/C++ object cache")
                    config = next(s for s in steps if s.get("name") == f"Configure {launcher}")
                    build = next(s for s in steps if s.get("name") == "Configure and build")
                    keys = next(s for s in steps if s.get("id") == "cache-keys")
                    self.assertIn('"$CACHE_OS" "$CACHE_ARCH" "$native_inputs"', keys["run"])
                    self.assertEqual(cache["uses"], "actions/cache@v5")
                    self.assertEqual(cache["with"]["path"], OBJECT_DIR)
                    self.assertEqual(cache["with"]["restore-keys"], prefix)
                    revision = "github.sha" if workflow == "ci" else "needs.plan.outputs.source-commit"
                    self.assertEqual(cache["with"]["key"], prefix + "${{ github.workflow }}-"
                                     + "${{ " + revision + " }}")
                    self.assertEqual(config["env"][f"{launcher.upper()}_DIR"], OBJECT_DIR)
                    self.assertLess(steps.index(cache), steps.index(config))
                    self.assertLess(steps.index(config), steps.index(build))
                    for lang in ("C", "CXX"):
                        self.assertIn(f"-DCMAKE_{lang}_COMPILER_LAUNCHER={launcher}", build["run"])

    def test_ci_preserves_gates_and_wires_all_platforms(self):
        workflow = load_workflow(WORKFLOWS / "ci.yml")
        self.assertEqual(workflow["on"]["merge_group"]["types"], ["checks_requested"])
        self.assert_windows_sdk_key(workflow)
        platforms = {
            "linux-x64": ("linux", "x86_64"),
            "macos-arm64": ("macos", "aarch64"),
            "windows-x64": ("windows", "x86_64"),
        }
        for name, (os_name, arch) in platforms.items():
            with self.subTest(platform=name):
                job = workflow["jobs"][name]
                self.assertEqual((job["env"]["CACHE_OS"], job["env"]["CACHE_ARCH"]),
                                 (os_name, arch))
                steps = job["steps"]
                self.assert_cache_layers(steps, ("bridge", "runtime", "compiler"))
                build = next(step for step in steps if step.get("name") == "Configure and build")
                self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", build["run"])
                self.assertIn("ci_enable_cxx.cmake", build["run"])
                self.assertIn("-DKEEL_PREBUILT_STAGE1_COMPILER=", build["run"])
                if os_name == "linux":
                    self.assertIn("-DKEEL_NATIVE_SANITIZER_TESTS=ON", build["run"])
                    self.assertNotIn("-DKEEL_PREBUILT_RUNTIME_DIR=", build["run"])
                    cold = next(step for step in steps if
                                step.get("name") == "Verify cold-seed bootstrap fixed point")
                    self.assertRegex(cold["run"], r"-DKEEL_PREBUILT_STAGE1_COMPILER=\s")
                    self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", cold["run"])
                    self.assertIn("verify_bootstrap.sh", cold["run"])
                    self.assertEqual(cold["env"]["KEEL_CGU_CACHE"], "0")
                else:
                    self.assertIn("-DKEEL_PREBUILT_RUNTIME_DIR=", build["run"])
                if os_name != "windows":
                    discovery = next(step for step in steps if
                                     step.get("name") == "Run discovered pure-Kova test suites")
                    self.assertIn(f"python3 scripts/discover_kova_tests.py "
                                  f"--compiler build/{name}-release/kova --parallel 4",
                                  discovery["run"])

    def test_nightly_keeps_bootstrap_fresh_on_all_platforms(self):
        workflow = load_workflow(WORKFLOWS / "nightly.yml")
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "0 18 * * *"}])
        self.assert_windows_sdk_key(workflow)
        jobs = workflow["jobs"]
        self.assertEqual({entry["cache-arch"] for entry in
                          jobs["linux"]["strategy"]["matrix"]["include"]},
                         {"x86_64", "aarch64"})
        for name in ("linux", "macos-arm64", "windows-x64"):
            with self.subTest(platform=name):
                steps = jobs[name]["steps"]
                self.assert_cache_layers(steps, ("bridge", "runtime"))
                self.assertFalse(any(step.get("id") in {"cache-compiler", "restore-compiler"}
                                     for step in steps))
                build = next(step for step in steps if step.get("name") == "Configure and build")
                fixed_point = next(step for step in steps if
                                   step.get("name") == "Verify public compiler bootstrap fixed point")
                self.assertRegex(build["run"], r"-DKEEL_PREBUILT_STAGE1_COMPILER=\s")
                self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", build["run"])
                self.assertIn("-DKEEL_PREBUILT_RUNTIME_DIR=", build["run"])
                script = "verify_bootstrap.ps1" if name == "windows-x64" else "verify_bootstrap.sh"
                self.assertIn(script, fixed_point["run"])
                for step in (build, fixed_point):
                    self.assertEqual(step["env"]["KEEL_NO_CACHE"], "1")
                    for flag in ("KEEL_CACHE_ACCEL", "KEEL_FRONTEND_CACHE", "KEEL_CGU_CACHE"):
                        self.assertEqual(step["env"][flag], "0")


if __name__ == "__main__":
    unittest.main()
