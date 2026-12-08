"""Verify the cache wiring and fresh bootstrap gates in GitHub Actions."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
DRAFT_PR_GUARD = "github.event_name != 'pull_request' || !github.event.pull_request.draft"
WINDOWS_SDK_KEY = "windows-x86_64-toolchain-sdk-v1-${{ hashFiles('toolchain-sdk.lock.json') }}"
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

    def test_ci_routes_platform_jobs_and_skips_draft_builds(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        for platform, output, followups in (
            ("linux-x64", "run_linux", ("tests", "extras")),
            ("macos-arm64", "run_macos", ()),
            ("windows-x64", "run_windows", ("tests",)),
        ):
            with self.subTest(platform=platform):
                selected = f"needs.ci-escalation.outputs.{output} == 'true'"
                build_name = f"{platform}-build"
                build = jobs[build_name]
                self.assertEqual(build["if"], f"({DRAFT_PR_GUARD}) && {selected}")
                self.assertEqual(build["needs"], ["ci-escalation"])
                for followup in followups:
                    job = jobs[f"{platform}-{followup}"]
                    self.assertEqual(job["if"], selected)
                    self.assertEqual(job["needs"], ["ci-escalation", build_name])
                self.assertEqual(jobs[platform]["if"], "always()")

        cold = jobs["linux-x64-cold-seed"]
        self.assertEqual(cold["needs"], "ci-escalation")
        self.assertEqual(cold["if"],
                         f"({DRAFT_PR_GUARD}) && needs.ci-escalation.outputs.cold_seed == 'true'")
        for job in ("ci-escalation", "prebuilt-suites"):
            self.assertNotIn("if", jobs[job])

    def test_release_smoke_runs_for_ready_main_pull_requests_and_manual_dispatch(self):
        workflow = load_workflow(WORKFLOWS / "release-smoke.yml")
        self.assertEqual(set(workflow["on"]), {"pull_request", "workflow_dispatch"})
        self.assertEqual(workflow["on"]["pull_request"], {
            "branches": ["main"],
            "types": ["opened", "reopened", "synchronize", "ready_for_review"],
            "paths": [
                "scripts/install.sh",
                "scripts/install.ps1",
                "scripts/package_release.sh",
                "scripts/package_release.ps1",
                "scripts/build_sysroot_stubs.py",
                "scripts/smoke_baremetal_sdk.sh",
                "tests/test_install_scripts.py",
                ".github/workflows/release-smoke.yml",
            ],
        })
        for name, job in workflow["jobs"].items():
            with self.subTest(job=name):
                expected = "github.event_name == 'workflow_dispatch'" if name == "baremetal" else DRAFT_PR_GUARD
                self.assertEqual(job.get("if"), expected)

    def assert_cache_layers(self, steps, layers):
        by_id = {step["id"]: step for step in steps if "id" in step}
        build = next(step for step in steps if step.get("name") == "Configure and build")
        handoff = next(step for step in steps if step.get("name") in (
            "Pack the CTest inputs", "Test the public Stage-1 compiler and native libraries",
        ))
        keys = by_id["cache-keys"]
        is_ci = '--stage1-toolchain "$native_inputs"' in keys["run"]
        self.assertIn('ci_cache_helper.py keys --os "$CACHE_OS" --arch "$CACHE_ARCH"', keys["run"])
        self.assertIn("--build-type Release --github-output", keys["run"])
        self.assertIn("runner.os == 'Windows' && 'python' || 'python3'", keys["run"])
        self.assertEqual(keys["env"]["KEEL_GLOBAL_CACHE_DIR"], CAS_DIR)
        self.assertIn("KEEL_GLOBAL_CACHE_DIR=%s", keys["run"])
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
                self.assertIn(f"steps.cache-keys.outputs.{layer.replace('-', '_')}_action_key", key)
                if is_ci:
                    self.assertNotIn("runtime_action_key", key)
                else:
                    self.assertIn("steps.cache-keys.outputs.native_inputs", key)
                self.assertIn(f"ci_cache_helper.py restore --layer {layer}", verify["run"])
                self.assertIn("--github-output", verify["run"])
                self.assertEqual(verify["env"]["CACHE_KEY"], key)
                self.assertIn(f"ci_cache_helper.py stage --layer {layer}", stage["run"])
                self.assertEqual(stage["env"]["CACHE_KEY"], key)
                condition = f"steps.restore-{layer}.outputs.hit != 'true'"
                if is_ci:
                    self.assertTrue(stage["if"].startswith(condition + " && "))
                    self.assertIn("steps.prebuilt.outcome == 'success'", stage["if"])
                else:
                    self.assertEqual(stage["if"], condition)
                self.assertLess(steps.index(keys), steps.index(restore))
                self.assertLess(steps.index(restore), steps.index(verify))
                self.assertLess(steps.index(verify), steps.index(build))
                self.assertLess(steps.index(build), steps.index(stage))
                save = self.assert_cache_save(steps, path, key, stage)
                self.assertLess(steps.index(save), steps.index(handoff))

        cas = by_id["cache-cas"]
        self.assertEqual(cas["uses"], "actions/cache/restore@v5")
        prefix = "stage1_" if is_ci else ""
        self.assertEqual(cas["with"], {
            "path": CAS_DIR,
            "key": "${{ steps.cache-keys.outputs." + prefix + "cas_action_key }}",
            "restore-keys": "${{ steps.cache-keys.outputs." + prefix + "cas_restore_prefix }}",
        })
        self.assertLess(steps.index(cas), steps.index(build))
        prune = by_id["prune-cas"]
        budget = '"${CAS_MAX_MB:-768}"' if is_ci else "480"
        self.assertIn('ci_cache_helper.py prune-cas --cas-dir "$KEEL_GLOBAL_CACHE_DIR" '
                      f'--max-mb {budget}', prune["run"])
        self.assertEqual(prune["if"], "steps.cache-cas.outputs.cache-hit != 'true'")
        save = self.assert_cache_save(steps, CAS_DIR, cas["with"]["key"], prune,
                                      bootstrap_provenance=is_ci)
        self.assertLess(steps.index(build), steps.index(prune))
        if is_ci:
            self.assertLess(steps.index(save), steps.index(handoff))
        else:
            self.assertLess(steps.index(handoff), steps.index(prune))

    def assert_cache_save(self, steps, path, key, preparer, *, bootstrap_provenance=False):
        save = next(step for step in steps if step.get("uses") == "actions/cache/save@v5"
                    and step["with"]["path"] == path)
        self.assertEqual(save["with"]["key"], key)
        condition = f"steps.{preparer['id']}.outcome == 'success'"
        if bootstrap_provenance:
            condition += (" && (steps.prebuilt.outcome == 'success' || "
                          "steps.restore-stage1-objects.outputs.hit == 'true')")
        self.assertEqual(save["if"], condition)
        self.assertIs(save["continue-on-error"], True)
        self.assertLess(steps.index(preparer), steps.index(save))
        return save

    def assert_windows_sdk_key(self, steps):
        sdk = next(step for step in steps if step.get("id") == "llvm-cache")
        self.assertEqual(sdk["uses"], "actions/cache/restore@v5")
        self.assertEqual(sdk["with"]["key"], WINDOWS_SDK_KEY)

    def test_ci_uses_pinned_sdks_in_every_native_job(self):
        path = WORKFLOWS / "ci.yml"
        workflow_text = path.read_text(encoding="utf-8")
        self.assertNotIn("apt.llvm.org", workflow_text)
        self.assertNotIn("/usr/lib/llvm-23", workflow_text)
        self.assertNotRegex(workflow_text, r"brew (?:install|--prefix) [^\n]*\b(?:llvm|lld)\b")

        jobs = load_workflow(path)["jobs"]
        nightly = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        targets = {
            "linux-x86_64": ("linux-x64", ("build", "tests", "extras", "cold-seed")),
            "macos-arm64": ("macos-arm64", ("build",)),
            "windows-x86_64": ("windows-x64", ("build", "tests")),
        }
        for target, (platform, suffixes) in targets.items():
            cache_prefix = "linux-x64" if platform == "linux-x64" else target
            cache_path = "${{ runner.temp }}/kova-toolchain-sdk-" + target
            cache_key = cache_prefix + "-toolchain-sdk-v1-${{ hashFiles('toolchain-sdk.lock.json') }}"
            for suffix in suffixes:
                with self.subTest(target=target, job=suffix):
                    steps = jobs[f"{platform}-{suffix}"]["steps"]
                    restore = next(step for step in steps if step.get("id") == "llvm-cache")
                    self.assertEqual(restore["uses"], "actions/cache/restore@v5")
                    self.assertEqual(restore["with"], {"path": cache_path, "key": cache_key})
                    fetch = next(step for step in steps
                                 if "scripts/fetch_toolchain_sdk.py" in step.get("run", ""))
                    temp = "$env:RUNNER_TEMP" if platform == "windows-x64" else "$RUNNER_TEMP"
                    self.assertIn(f'--target {target} --dest "{temp}/kova-toolchain-sdk-{target}" '
                                  "--github-env", fetch["run"])
                    self.assertNotIn("if", fetch)
                    self.assertLess(steps.index(restore), steps.index(fetch))
                    if (platform, suffix) != ("windows-x64", "tests"):
                        save = next(step for step in steps
                                    if step.get("uses") == "actions/cache/save@v5"
                                    and step["with"]["path"] == cache_path)
                        self.assertEqual(save["with"]["key"], "${{ steps.llvm-cache.outputs.cache-primary-key }}")
                        self.assertEqual(save["if"], "steps.llvm-cache.outputs.cache-hit != 'true'")
                        self.assertLess(steps.index(fetch), steps.index(save))
                    if suffix == "build":
                        fingerprint = next(step for step in steps if step.get("id") == "cache-keys")
                        self.assertLess(steps.index(fetch), steps.index(fingerprint))
                        for source in ("toolchain-sdk.lock.json", "sdk-metadata.json", ".kova-sdk-sha256",
                                       '"$CC" --version', '"$CXX" --version', "$VCToolsVersion"):
                            self.assertIn(source, fingerprint["run"])
                        if platform != "windows-x64":
                            tools = next(step for step in steps if step.get("name") == "Set up pinned Clang tools")
                            for tool in ("llvm-ar", "llvm-objdump", "llvm-strip", "llvm-dwarfdump"):
                                self.assertIn(tool, tools["run"])

        nightly_linux = next(step for step in nightly["linux"]["steps"]
                             if step.get("id") == "linux-llvm-cache")
        linux_matrix = next(entry for entry in nightly["linux"]["strategy"]["matrix"]["include"]
                            if entry["target"] == "linux-x86_64")
        ci_linux = next(step for step in jobs["linux-x64-build"]["steps"]
                        if step.get("id") == "llvm-cache")
        self.assertEqual(nightly_linux["with"]["key"].replace("${{ matrix.job }}", linux_matrix["job"]),
                         ci_linux["with"]["key"])

    def test_native_object_caches_roll_across_revisions(self):
        prefix = "${{ steps.cache-keys.outputs.object_restore_prefix }}"
        for workflow, linux in (("ci", "linux-x64"), ("nightly", "linux")):
            jobs = load_workflow(WORKFLOWS / f"{workflow}.yml")["jobs"]
            for platform in (linux, "macos-arm64", "windows-x64"):
                with self.subTest(workflow=workflow, platform=platform):
                    build_job = f"{platform}-build" if workflow == "ci" else platform
                    steps = jobs[build_job]["steps"]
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
        jobs = workflow["jobs"]
        self.assert_windows_sdk_key(jobs["windows-x64-build"]["steps"])
        self.assert_windows_sdk_key(jobs["windows-x64-tests"]["steps"])
        platforms = {
            "linux-x64": ("linux", "x86_64"),
            "macos-arm64": ("macos", "aarch64"),
            "windows-x64": ("windows", "x86_64"),
        }
        for name, (os_name, arch) in platforms.items():
            with self.subTest(platform=name):
                job = jobs[f"{name}-build"]
                self.assertEqual((job["env"]["CACHE_OS"], job["env"]["CACHE_ARCH"]),
                                 (os_name, arch))
                steps = job["steps"]
                self.assert_cache_layers(steps, ("stage1-objects", "stage1-harness", "runtime-core"))
                build = next(step for step in steps if step.get("name") == "Configure and build")
                self.assertNotIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", build["run"])
                self.assertNotIn("-DKEEL_PREBUILT_RUNTIME_DIR=", build["run"])
                self.assertIn("-DKEEL_CACHE_STAGE1_OBJECTS=ON", build["run"])
                self.assertIn("-DKEEL_PREBUILT_STAGE1_OBJECTS=", build["run"])
                self.assertIn("-DKEEL_PREBUILT_RUNTIME_CORE_DIR=", build["run"])
                self.assertIn("-DKEEL_RUNTIME_CORE_PRODUCER_KEY=", build["run"])
                self.assertEqual(build["env"]["KEEL_CACHE_DIR"], "")
                self.assertEqual(build["env"]["KOVA_CACHE_STATS"], "1")
                if os_name != "windows":
                    self.assertIn("-DKOVA_STATIC_TOOLCHAIN=ON", build["run"])
                    self.assertIn('-DLLVM_DIR="$LLVM_ROOT/lib/cmake/llvm"', build["run"])
                    self.assertIn('-DLLD_DIR="$LLVM_ROOT/lib/cmake/lld"', build["run"])
                if os_name == "linux":
                    self.assertIn('-DKOVA_MUSL_SYSROOT="$KOVA_MUSL_SYSROOT"', build["run"])
                    self.assertIn("-DKEEL_NATIVE_SANITIZER_TESTS=ON", build["run"])
                    self.assertIn("-DKEEL_LINUX_CI_TEST_SHARDS=ON", build["run"])
                    extras = jobs["linux-x64-extras"]
                    self.assertEqual(extras["strategy"], {
                        "fail-fast": False,
                        "matrix": {"shard": [1, 2]},
                    })
                    self.assertEqual(extras["env"]["CAS_SHARD_PREFIX"],
                                     "kova-cas-tests-v1-linux-x64-extras-"
                                     "${{ matrix.shard }}-")
                    discovery = next(step for step in extras["steps"] if
                                     step.get("name") == "Run discovered pure-Kova test suites")
                    self.assertEqual(
                        discovery["run"],
                        'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
                        '--parallel 4 --shard "${{ matrix.shard }}/2" --timeout 300',
                    )
                    self.assertFalse(any("verify_stage1_parity.sh" in step.get("run", "")
                                         for step in extras["steps"]))
                if os_name == "macos":
                    self.assertIn("-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0", build["run"])
                    discovery = next(step for step in steps if
                                     step.get("name") == "Run discovered pure-Kova test suites")
                    self.assertEqual(
                        discovery["run"],
                        'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
                        "--force-parallel --parallel 3 --timeout 300",
                    )

    def test_cold_seed_gates_ci_and_remains_scheduled_nightly(self):
        name = "linux-x64-cold-seed"
        ci = load_workflow(WORKFLOWS / "ci.yml")
        nightly = load_workflow(WORKFLOWS / "nightly.yml")
        gate = ci["jobs"]["linux-x64"]
        self.assertIn("ci-escalation", gate["needs"])
        self.assertIn(name, gate["needs"])
        step = next(step for step in gate["steps"] if "COLD_SEED_RESULT" in step.get("env", {}))
        self.assertEqual(step["env"]["COLD_SEED_RESULT"], "${{ needs.linux-x64-cold-seed.result }}")
        self.assertIn("false:skipped|true:success", step["run"])
        ci_cold = next(step for step in ci["jobs"][name]["steps"]
                       if step.get("name") == "Verify cold-seed bootstrap fixed point")
        self.assertIn("-DKOVA_STATIC_TOOLCHAIN=ON", ci_cold["run"])
        self.assertIn('-DKOVA_MUSL_SYSROOT="$KOVA_MUSL_SYSROOT"', ci_cold["run"])
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", ci_cold["run"])
        self.assertIn("verify_bootstrap.sh", ci_cold["run"])

        self.assertEqual(set(nightly["on"]), {"schedule", "workflow_dispatch"})
        self.assertIn("0 18 * * *", {entry["cron"] for entry in nightly["on"]["schedule"]})
        cold = next(step for step in nightly["jobs"][name]["steps"]
                    if step.get("name") == "Verify cold-seed bootstrap fixed point")
        self.assertRegex(cold["run"], r"-DKEEL_PREBUILT_STAGE1_COMPILER=\s")
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", cold["run"])
        self.assertIn("verify_bootstrap.sh", cold["run"])
        self.assertEqual(cold["env"], {
            "KEEL_NO_CACHE": "1",
            "KEEL_CACHE_ACCEL": "0",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_CGU_CACHE": "0",
        })

    def test_nightly_retains_full_stage1_parity(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        for platform in ("linux", "macos-arm64"):
            with self.subTest(platform=platform):
                self.assertTrue(any("verify_stage1_parity.sh" in step.get("run", "")
                                    and "--gate=all" in step["run"] for step in jobs[platform]["steps"]))

    def test_platform_shards_consume_one_build_and_save_separate_cas_snapshots(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        expected = {
            "linux-x64": 6,
            "windows-x64": 3,
        }
        prefixes = {
            "linux-x64": "kova-cas-tests-v2-linux-x64-${{ matrix.shard }}-",
            "windows-x64": "kova-cas-tests-v1-windows-x64-${{ matrix.shard }}-",
        }
        extras_prefix = "kova-cas-tests-v1-linux-x64-extras-${{ matrix.shard }}-"
        for platform, count in expected.items():
            with self.subTest(platform=platform):
                build_id = f"{platform}-build"
                build = jobs[build_id]
                shards = jobs[f"{platform}-tests"]
                self.assertEqual(shards["strategy"], {
                    "fail-fast": False, "matrix": {"shard": list(range(1, count + 1))},
                })
                self.assertEqual(shards["env"]["CAS_SHARD_PREFIX"], prefixes[platform])
                consumers = [shards]
                if platform == "linux-x64":
                    extras = jobs[f"{platform}-extras"]
                    self.assertEqual(extras["strategy"], {
                        "fail-fast": False, "matrix": {"shard": [1, 2]},
                    })
                    self.assertEqual(extras["env"]["CAS_SHARD_PREFIX"], extras_prefix)
                    consumers.append(extras)
                upload = next(step for step in build["steps"] if "upload-artifact" in step.get("uses", ""))
                self.assertEqual(upload["with"]["name"], "${{ github.job }}-ctest")
                for job in consumers:
                    self.assertEqual(job["needs"], ["ci-escalation", build_id])
                    self.assertEqual(job["runs-on"], build["runs-on"])
                    self.assertEqual(job["env"]["BUILD_JOB"], build_id)
                    self.assertEqual(job["env"]["BUILD_DIR"], build["env"]["BUILD_DIR"])
                    self.assertEqual(job["env"]["CAS_MAX_MB"], "192")
                    if platform == "linux-x64":
                        for variable in ("HOST_CLANG_VERSION", "HOST_CLANG_SHA256"):
                            self.assertEqual(job["env"][variable], build["env"][variable])
                        setup = "Set up pinned Clang tools"
                        self.assertEqual(next(step for step in job["steps"] if step.get("name") == setup),
                                         next(step for step in build["steps"] if step.get("name") == setup))
                    steps = job["steps"]
                    download = next(step for step in steps if "download-artifact" in step.get("uses", ""))
                    self.assertEqual(download["with"]["name"], "${{ env.BUILD_JOB }}-ctest")
                    restore = next(step for step in steps if step.get("id") == "cache-cas")
                    self.assertEqual(restore["uses"], "actions/cache/restore@v5")
                    self.assertEqual(restore["with"]["path"], CAS_DIR)
                    self.assertIn("env.CAS_SHARD_PREFIX", restore["with"]["restore-keys"])
                    self.assertIn("needs[env.BUILD_JOB].outputs.cas-prefix",
                                  restore["with"]["restore-keys"])
                    self.assertEqual(restore["with"]["key"],
                                     "${{ env.CAS_SHARD_PREFIX }}${{ github.sha }}")
                    prune = next(step for step in steps if step.get("id") == "prune-cas")
                    self.assert_cache_save(steps, CAS_DIR, restore["with"]["key"], prune)

        macos = jobs["macos-arm64-build"]
        self.assertEqual(macos["runs-on"], "macos-15")
        self.assertNotIn("strategy", macos)
        self.assertNotIn("macos-arm64-tests", jobs)
        self.assertNotIn("macos-arm64-extras", jobs)
        self.assertFalse(any("upload-artifact" in step.get("uses", "")
                             for step in macos["steps"]))
        discovery = next(step for step in macos["steps"]
                         if step.get("name") == "Run discovered pure-Kova test suites")
        self.assertEqual(
            discovery["run"],
            'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
            "--force-parallel --parallel 3 --timeout 300",
        )

    def test_windows_ctest_archive_uses_workspace_as_current_directory(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        for action, job in (("Pack", "build"), ("Unpack", "tests")):
            with self.subTest(action=action):
                step = next(step for step in jobs[f"windows-x64-{job}"]["steps"]
                            if step.get("name") == f"{action} the CTest inputs")
                self.assertEqual(step["shell"], "bash")
                self.assertNotRegex(step["run"].replace("\\\n", " "), r"\btar\s+[^\n]*\s-C\s")
                self.assertIn('workspace=$(cygpath -au "$workspace")', step["run"])
                self.assertIn('runner_temp=$(cygpath -au "$runner_temp")', step["run"])
                self.assertIn('cd "$workspace"', step["run"])

    @unittest.skipUnless(shutil.which("ctest") and shutil.which("bash"), "requires CTest and Bash")
    def test_shards_cover_the_ctest_inventory_once(self):
        workflow = load_workflow(WORKFLOWS / "ci.yml")
        job = workflow["jobs"]["linux-x64-tests"]
        step = next(step for step in job["steps"]
                    if step.get("name") == "Test the public Stage-1 compiler and native libraries")
        names = [f"test_{index}" for index in range(12)]
        golden = ["keelc_stage1_golden_sentinels_1", "keelc_stage1_golden_sentinels_2"]
        names.extend([*golden, "keelc_cgu_codegen_tests"])
        count = len(job["strategy"]["matrix"]["shard"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            build = root / "build" / "linux-x64-release"
            build.mkdir(parents=True)
            ctest = Path(shutil.which("ctest")).as_posix()
            (build / "CTestTestfile.cmake").write_text(
                "".join(f'add_test({name} "{ctest}" --version)\n' for name in names)
                + "".join(f"set_tests_properties({name} PROPERTIES COST 240 PROCESSORS 4)\n"
                          for name in golden),
                encoding="utf-8",
            )
            # Run CTest's real inventory and selection, without launching test processes.
            wrapper = root / "ctest"
            wrapper.write_text(
                '#!/bin/bash\n'
                f'if [[ "$*" == *--show-only=json-v1* ]]; then exec "{ctest}" "$@"; fi\n'
                f'exec "{ctest}" "$@" --show-only=json-v1\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            (root / "scripts").mkdir()
            shutil.copyfile(WORKFLOWS.parents[1] / "scripts/run_ctest_shard.py",
                            root / "scripts/run_ctest_shard.py")
            (root / "CMakePresets.json").write_text(json.dumps({
                "version": 4,
                "configurePresets": [{
                    "name": "linux-x64-release", "generator": "Ninja",
                    "binaryDir": "${sourceDir}/build/linux-x64-release",
                }],
                "testPresets": [{
                    "name": "linux-x64-release", "configurePreset": "linux-x64-release",
                }],
            }), encoding="utf-8")
            executed = []
            for shard in job["strategy"]["matrix"]["shard"]:
                with self.subTest(shard=shard):
                    result = subprocess.run(
                        ["bash", "-e", "-c", step["run"]],
                        cwd=root, env={**os.environ, "BUILD_DIR": "build/linux-x64-release",
                                       "SHARD": str(shard), "SHARD_COUNT": str(count),
                                       "PATH": f"{root}{os.pathsep}{os.environ['PATH']}"},
                        text=True, capture_output=True, check=True,
                    )
                    selected = [test["name"] for test in json.loads(result.stdout)["tests"]]
                    self.assertTrue(selected)
                    if shard <= len(golden):
                        self.assertEqual(selected, [golden[shard - 1]])
                    executed.extend(selected)
            self.assertCountEqual(executed, names)

    def test_nightly_keeps_bootstrap_fresh_on_all_platforms(self):
        workflow = load_workflow(WORKFLOWS / "nightly.yml")
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "0 18 * * *"}])
        jobs = workflow["jobs"]
        self.assert_windows_sdk_key(jobs["windows-x64"]["steps"])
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
