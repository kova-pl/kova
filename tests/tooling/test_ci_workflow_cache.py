"""Verify the cache wiring and fresh bootstrap gates in GitHub Actions."""

import json
import os
import re
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from textwrap import dedent
import unittest

try:
    import yaml
except ImportError:
    yaml = None


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
sys.path.insert(0, str(WORKFLOWS.parents[1] / "scripts"))
import ci_cache_helper
import fetch_toolchain_sdk

DRAFT_PR_GUARD = "github.event_name != 'pull_request' || !github.event.pull_request.draft"
MAIN_REF = "github.ref == 'refs/heads/main'"
REGULAR_CI = "inputs.warm_only != true"
CACHE_DIR = "${{ runner.temp }}/kova-ci-cache"
CAS_DIR = "$KEEL_GLOBAL_CACHE_DIR"
OBJECT_DIR = "${{ runner.temp }}/kova-ci-objects"


def load_workflow(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _github_path_matches(path: str, pattern: str) -> bool:
    regex = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            regex.append(r"(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            regex.append(r".*")
            index += 2
        elif pattern[index] == "*":
            regex.append(r"[^/]*")
            index += 1
        elif pattern[index] == "?":
            regex.append(r"[^/]")
            index += 1
        else:
            regex.append(re.escape(pattern[index]))
            index += 1
    return re.fullmatch("".join(regex), path) is not None


@unittest.skipIf(yaml is None, "PyYAML is required to validate workflow aliases and jobs")
class WorkflowCacheTests(unittest.TestCase):
    def test_all_workflows_parse(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            with self.subTest(workflow=path.name):
                self.assertIsInstance(load_workflow(path)["jobs"], dict)

    def test_ci_cache_actions_are_explicit_and_only_save_on_main(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        for job, config in jobs.items():
            for step in config["steps"]:
                action = step.get("uses", "")
                if not action.startswith(("actions/cache@", "actions/cache/")):
                    continue
                with self.subTest(job=job, step=step.get("name")):
                    self.assertIn(action, {"actions/cache/restore@v5", "actions/cache/save@v5"})
                    if action == "actions/cache/save@v5":
                        self.assertTrue(step.get("if", "").startswith(f"{MAIN_REF} && "))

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
                build_guard = f"({DRAFT_PR_GUARD}) && {selected}"
                if platform == "macos-arm64":
                    self.assertEqual(build["needs"], ["ci-escalation", "macos-warm-admission"])
                    self.assertEqual(build["if"],
                                     "always() && !cancelled() && needs.ci-escalation.result == 'success' && "
                                     f"{build_guard} && ({REGULAR_CI} || "
                                     "(needs.macos-warm-admission.result == 'success' && "
                                     "needs.macos-warm-admission.outputs.admitted == 'true'))")
                else:
                    self.assertEqual(build["needs"], ["ci-escalation"])
                    self.assertEqual(build["if"], build_guard)
                for followup in followups:
                    job = jobs[f"{platform}-{followup}"]
                    self.assertEqual(job["if"], f"{REGULAR_CI} && {selected}")
                    self.assertEqual(job["needs"], ["ci-escalation", build_name])
                self.assertEqual(jobs[platform]["if"], f"always() && {REGULAR_CI}")

        cold = jobs["linux-x64-cold-seed"]
        self.assertEqual(cold["needs"], "ci-escalation")
        self.assertEqual(cold["if"],
                         f"{REGULAR_CI} && ({DRAFT_PR_GUARD}) && needs.ci-escalation.outputs.cold_seed == 'true'")
        self.assertNotIn("if", jobs["ci-escalation"])
        self.assertEqual(jobs["prebuilt-suites"]["if"], REGULAR_CI)

    def test_macos_sdk_lld_fallback_rewrites_sdk_linkers(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        steps = jobs["macos-arm64-build"]["steps"]
        fetch_index = next(index for index, step in enumerate(steps)
                           if step.get("name") == "Fetch the pinned macOS toolchain SDK")
        fallback = steps[fetch_index + 1]
        self.assertEqual(fallback.get("name"), "Verify or fallback macOS SDK lld")
        run = fallback["run"]
        self.assertIn('"$LLVM_ROOT/bin/wasm-ld" --version', run)
        self.assertIn('"$LLVM_ROOT/bin/ld.lld" --version', run)
        self.assertIn('export PATH="/opt/homebrew/bin:$PATH"', run)
        self.assertIn('brew --prefix lld', run)
        self.assertIn('/opt/homebrew/opt/lld/bin', run)
        self.assertIn('/opt/homebrew/bin', run)
        self.assertIn('export PATH="$fallback_bin:$PATH"', run)
        self.assertIn("brew install lld", run)
        self.assertIn('echo "$fallback_bin" >> "$GITHUB_PATH"', run)
        self.assertIn('for tool in lld wasm-ld ld.lld ld64.lld lld-link; do', run)
        self.assertIn('rm -f "$LLVM_ROOT/bin/$tool"', run)
        self.assertIn('ln -s "$lld_bin" "$LLVM_ROOT/bin/$tool"', run)
        self.assertIn('"$LLVM_ROOT/bin/wasm-ld" --version', run)
        self.assertIn('"$LLVM_ROOT/bin/ld.lld" --version', run)

    def test_linux_toolchain_steps_use_shared_reuse_validation(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        for job_name in ("linux-x64-build", "linux-x64-tests", "linux-x64-extras", "linux-x64-cold-seed"):
            with self.subTest(job=job_name):
                runs = {step.get("name"): step.get("run", "") for step in jobs[job_name]["steps"]}
                self.assertIn("--reuse-existing /opt/kova-host-tools", runs["Fetch the pinned Clang host tools"])
                self.assertIn("--reuse-existing /opt/kova-sdk", runs["Fetch the pinned Linux toolchain SDK"])
                self.assertIn("--github-env", runs["Fetch the pinned Clang host tools"])
                self.assertIn("--github-env", runs["Fetch the pinned Linux toolchain SDK"])
                self.assertNotIn("llvm-config", runs["Fetch the pinned Linux toolchain SDK"])

    def test_ci_toolchain_fetch_commands_parse_with_fetch_toolchain_sdk(self):
        workflow_text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        lines = workflow_text.splitlines()
        commands = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if "scripts/fetch_toolchain_sdk.py" not in line:
                index += 1
                continue
            command = line.split("scripts/fetch_toolchain_sdk.py", 1)[1]
            while command.rstrip().endswith("\\") and index + 1 < len(lines):
                command = command.rstrip()[:-1] + " " + lines[index + 1].strip()
                index += 1
            commands.append(command)
            index += 1

        self.assertGreaterEqual(len(commands), 4)
        parser = fetch_toolchain_sdk.build_parser()
        for command in commands:
            with self.subTest(command=command):
                arguments = shlex.split(command)
                arguments = [
                    "linux-x86_64" if argument == "$HOST_TOOLS_TARGET" else argument
                    for argument in arguments
                ]
                parsed = parser.parse_args(arguments)
                self.assertIsNotNone(parsed.target)

    def test_linux_dependency_fallback_supports_root_containers(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        run = next(step["run"] for step in jobs["linux-x64-build"]["steps"]
                   if step.get("name") == "Install Ubuntu build dependencies")
        self.assertIn('if [[ "$(id -u)" == 0 ]]; then', run)
        self.assertIn('apt_prefix=()', run)
        self.assertIn('apt_prefix=(sudo)', run)
        self.assertIn('"${apt_prefix[@]}" apt-get update', run)

    def test_ghcr_jobs_install_oras_before_authentication(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        authenticated_jobs = []
        for job_name, job in jobs.items():
            steps = job.get("steps", [])
            for index, step in enumerate(steps):
                if step.get("name") != "Authenticate oras with GHCR when available":
                    continue
                authenticated_jobs.append(job_name)
                setup = steps[index - 1]
                self.assertEqual(setup.get("uses"), "oras-project/setup-oras@v1")
                self.assertEqual(setup.get("if"), "runner.os == 'Windows' || runner.os == 'macOS'")
        self.assertEqual(set(authenticated_jobs), {
            "linux-x64-build", "macos-arm64-build", "windows-x64-build",
            "linux-x64-tests", "linux-x64-extras",
        })

    def test_non_linux_cache_jobs_have_zstd_available_for_tar_zst_archives(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        mac_dependencies = next(
            step["run"] for step in jobs["macos-arm64-build"]["steps"]
            if step.get("name") == "Install macOS build dependencies"
        )
        self.assertIn("command -v zstd >/dev/null || brew install zstd", mac_dependencies)
        windows_tools_index = next(
            index for index, step in enumerate(jobs["windows-x64-build"]["steps"])
            if step.get("name") == "Fetch the pinned Windows toolchain SDK"
        )
        archive_tools = jobs["windows-x64-build"]["steps"][windows_tools_index + 1]
        self.assertEqual(archive_tools.get("name"), "Verify Windows archive tools")
        self.assertIn("zstd --version", archive_tools.get("run", ""))

    def test_linux_jobs_guard_apt_get_for_z3_in_containers(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        linux_jobs = {name: job for name, job in jobs.items() if name.startswith("linux-")}
        self.assertTrue(linux_jobs)
        for job_name, job in linux_jobs.items():
            for step in job.get("steps", []):
                with self.subTest(job=job_name, step=step.get("name")):
                    self.assertNotRegex(step.get("run", ""), r"\bsudo\s+apt-get\b")

        parity = next(
            step["run"]
            for step in jobs["linux-x64-extras"]["steps"]
            if step.get("name") == "Run E1 four-consumer semantic parity suite"
        )
        self.assertIn("if ! command -v z3 >/dev/null; then", parity)
        self.assertIn('if [[ "$(id -u)" == 0 ]]; then', parity)
        self.assertIn("apt_prefix=()", parity)
        self.assertIn("apt_prefix=(sudo)", parity)
        self.assertIn("Cannot install z3 without root or sudo.", parity)
        self.assertIn('"${apt_prefix[@]}" apt-get update', parity)
        self.assertIn('"${apt_prefix[@]}" apt-get install -y --no-install-recommends z3', parity)

    def test_cache_warmer_calls_ci_on_main_for_build_inputs(self):
        workflow = load_workflow(WORKFLOWS / "ci-cache-warm.yml")
        ci = load_workflow(WORKFLOWS / "ci.yml")
        self.assertEqual(ci["on"]["workflow_call"]["inputs"]["warm_only"], {
            "description": "Build and save main-scoped CI caches without running tests",
            "required": False,
            "type": "boolean",
            "default": False,
        })
        self.assertEqual(set(ci["on"]), {"pull_request", "merge_group", "workflow_dispatch", "workflow_call"})
        self.assertEqual(workflow["name"], "CI Cache Warm")
        self.assertEqual(set(workflow["on"]), {"push", "workflow_dispatch"})
        push = workflow["on"]["push"]
        self.assertEqual(push["branches"], ["main"])
        self.assertLessEqual({
            "CMakeLists.txt", "CMakePresets.json", "cmake/**", "compiler/**", "runtime/**",
            "std/**", "sdk/**", "benchmarks/**", "bootstrap/**", "bootstrap.lock",
            "toolchain-sdk.lock.json", "toolchain-host-tools.lock.json",
            "scripts/bootstrap_lock.py", "scripts/ci_cache_helper.py", "scripts/ci_setup_musl_clang_runtime.sh",
            "scripts/ci_escalation.py", "scripts/fetch_toolchain_sdk.py", "scripts/gen_backend_rsp.py",
            "scripts/prepare_ci_kova.py", "scripts/stage_stage1_exe.py", "scripts/ci_macos_admission.py",
            "tests/stage_stage1_test_harness.py", "tests/stage1_conformance/stage1_test_harness.kova",
            "tests/stage1_conformance/kir_post_emit_verify_test.kova",
            "tests/stage1_conformance/diag_type_name_stdin_test.kova",
            "tests/migrated_l3/cgu_codegen_probe.kova", "tests/rt_c99/http_frame.kova",
            "tests/**/*.c", "tests/**/*.h", ".github/workflows/ci.yml", ".github/workflows/ci-cache-warm.yml",
        }, set(push["paths"]))
        self.assertEqual(workflow["concurrency"], {
            "group": "ci-cache-warm-${{ github.ref }}",
            "cancel-in-progress": False,
        })
        permission_rank = {"none": 0, "read": 1, "write": 2}
        for permission, required_level in ci["permissions"].items():
            with self.subTest(permission=permission):
                self.assertIn(permission, workflow["permissions"])
                self.assertGreaterEqual(
                    permission_rank[workflow["permissions"][permission]],
                    permission_rank[required_level],
                )
        self.assertEqual(workflow["jobs"], {"warm": {
            "if": MAIN_REF,
            "uses": "./.github/workflows/ci.yml",
            "with": {"warm_only": True},
        }})

    def test_cache_warmer_covers_every_native_source_suffix_in_every_root(self):
        paths = load_workflow(WORKFLOWS / "ci-cache-warm.yml")["on"]["push"]["paths"]
        for root in ci_cache_helper.NATIVE_SOURCE_ROOTS:
            for suffix in ci_cache_helper.NATIVE_SOURCE_SUFFIXES:
                with self.subTest(root=root, suffix=suffix):
                    for sample in (f"{root}/probe{suffix}", f"{root}/sub/probe{suffix}"):
                        self.assertTrue(
                            any(_github_path_matches(sample, pattern) for pattern in paths),
                            f"{sample} does not match the cache warmer path filter",
                        )
        for sample in ("tests/notes.md", "tests/sub/notes.py"):
            self.assertFalse(any(_github_path_matches(sample, pattern) for pattern in paths))
        self.assertFalse(_github_path_matches("tests/sub/a.c", "tests/*.c"))

    def test_only_the_mac_warmer_admission_job_reads_actions(self):
        ci = load_workflow(WORKFLOWS / "ci.yml")
        self.assertEqual(ci["permissions"], {"contents": "read", "packages": "write"})
        jobs = ci["jobs"]
        self.assertEqual({name: job["permissions"] for name, job in jobs.items()
                          if "permissions" in job}, {
            "macos-warm-admission": {"actions": "read", "contents": "read"},
        })
        admission = jobs["macos-warm-admission"]
        self.assertEqual(admission["runs-on"], "ubuntu-24.04")
        self.assertEqual(admission["needs"], ["ci-escalation"])
        self.assertEqual(admission["if"], "inputs.warm_only == true && needs.ci-escalation.outputs.run_macos == 'true'")
        self.assertEqual(admission["outputs"], {"admitted": "${{ steps.admission.outputs.admitted }}"})
        checkout, step = admission["steps"]
        self.assertEqual(checkout["with"]["sparse-checkout"], "/scripts/ci_macos_admission.py")
        self.assertEqual(step["id"], "admission")
        self.assertEqual(step["env"], {
            "GH_TOKEN": "${{ github.token }}",
            "GITHUB_REPOSITORY": "${{ github.repository }}",
            "MAX_WAIT_SECONDS": "600",
            "POLL_INTERVAL_SECONDS": "45",
        })
        self.assertEqual(step["run"],
                         'python3 scripts/ci_macos_admission.py --defer-on-busy --github-output "$GITHUB_OUTPUT"')

    def test_cache_warmer_skips_inline_tests_and_test_artifacts(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        for platform in ("linux-x64", "windows-x64"):
            steps = {step.get("name"): step for step in jobs[f"{platform}-build"]["steps"]}
            for name in ("Pack the CTest inputs", "Upload the CTest inputs"):
                self.assertEqual(steps[name]["if"], REGULAR_CI)
        steps = {step.get("name"): step for step in jobs["macos-arm64-build"]["steps"]}
        for name in ("Run compiler smoke suites", "Configure isolated test compiler cache",
                     "Test Stage-1, external std imports, and native libraries",
                     "Run discovered pure-Kova test suites", "Verify the VS Code LSP stdio client"):
            with self.subTest(step=name):
                self.assertIn(REGULAR_CI, steps[name]["if"])
        self.assertNotIn("if", steps["Test LLVM bridge ABI"])

    def test_pull_request_workflows_target_main_and_dev_branches(self):
        for name in ("ci.yml", "cpp-loc-guard.yml", "release-smoke.yml"):
            with self.subTest(workflow=name):
                workflow = load_workflow(WORKFLOWS / name)
                self.assertEqual(workflow["on"]["pull_request"]["branches"], ["main", "dev/*"])

    def test_release_smoke_runs_for_ready_pull_requests_and_manual_dispatch(self):
        workflow = load_workflow(WORKFLOWS / "release-smoke.yml")
        self.assertEqual(set(workflow["on"]), {"pull_request", "workflow_dispatch"})
        self.assertEqual(workflow["on"]["pull_request"], {
            "branches": ["main", "dev/*"],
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
            "Pack the CTest inputs", "Test Stage-1, external std imports, and native libraries",
        ))
        keys = by_id["cache-keys"]
        is_ci = any("cache-stage1-objects" == step.get("id") for step in steps)
        self.assertIn('ci_cache_helper.py native-keys', keys["run"])
        self.assertIn('--os "$CACHE_OS" --arch "$CACHE_ARCH"', keys["run"])
        self.assertIn("--build-type Release", keys["run"])
        self.assertIn('--llvm-root "$LLVM_ROOT"', keys["run"])
        self.assertIn("--github-output --explain", keys["run"])
        self.assertIn("runner.os == 'Windows' && 'python' || 'python3'", keys["run"])
        self.assertNotIn("NATIVE_CONFIG_HASH", keys["run"])
        self.assertNotIn("NATIVE_CONFIG_HASH", keys.get("env", {}))
        self.assertNotIn("KEEL_GLOBAL_CACHE_DIR", keys.get("env", {}))
        self.assertIn('export KEEL_GLOBAL_CACHE_DIR="${KEEL_GLOBAL_CACHE_DIR:-$RUNNER_TEMP/kova-ci-cas}"', keys["run"])
        self.assertIn("KEEL_GLOBAL_CACHE_DIR=%s", keys["run"])
        self.assertIn("KEEL_CGU_CACHE=1", keys["run"])
        self.assertIn("$GITHUB_ENV", keys["run"])

        for layer in layers:
            with self.subTest(layer=layer):
                step_layer = "shared-bridge" if layer == "bridge-shared" else layer
                restore = by_id[f"cache-{step_layer}"]
                verify = by_id[f"restore-{step_layer}"]
                stage = by_id[f"stage-{step_layer}"]
                path = f"{CACHE_DIR}/{layer}"
                self.assertIn("ghcr-restore", restore["run"])
                self.assertEqual(restore["env"]["CACHE_KEY"],
                                 "${{ steps.cache-keys.outputs." + layer.replace("-", "_") + "_action_key }}")
                key = restore["env"]["CACHE_KEY"]
                self.assertIn(f"steps.cache-keys.outputs.{layer.replace('-', '_')}_action_key", key)
                self.assertNotIn("native_inputs", key)
                self.assertIn(f"ci_cache_helper.py restore --layer {layer}", verify["run"])
                self.assertIn("--github-output", verify["run"])
                self.assertEqual(verify["env"]["CACHE_KEY"], key)
                self.assertIn(f"ci_cache_helper.py stage --layer {layer}", stage["run"])
                self.assertEqual(stage["env"]["CACHE_KEY"], key)
                condition = f"steps.restore-{step_layer}.outputs.hit != 'true'"
                if is_ci:
                    self.assertTrue(stage["if"].startswith(f"{MAIN_REF} && {condition} && "))
                    if layer != "bridge-shared":
                        self.assertIn("steps.prebuilt.outcome == 'success'", stage["if"])
                else:
                    self.assertEqual(stage["if"], condition)
                self.assertLess(steps.index(keys), steps.index(restore))
                self.assertLess(steps.index(restore), steps.index(verify))
                self.assertLess(steps.index(verify), steps.index(build))
                self.assertLess(steps.index(build), steps.index(stage))
                save = self.assert_cache_save(steps, path, key, stage, main_only=is_ci)
                self.assertLess(steps.index(save), steps.index(handoff))

        cas = by_id["cache-cas"]
        self.assertIn("ghcr-restore", cas["run"])
        prefix = "stage1_" if is_ci else ""
        cas_key = "${{ steps.cache-keys.outputs." + prefix + "cas_action_key }}"
        self.assertEqual(cas["env"]["CACHE_KEY"], cas_key)
        if is_ci:
            self.assertLess(steps.index(cas), steps.index(build))
        else:
            self.assertLess(steps.index(build), steps.index(cas))
            self.assertLess(steps.index(cas), steps.index(handoff))
        prune = by_id["prune-cas"]
        budget = '"${CAS_MAX_MB:-4096}"' if is_ci else "480"
        self.assertIn('ci_cache_helper.py prune-cas --cas-dir "$KEEL_GLOBAL_CACHE_DIR" '
                      f'--max-mb {budget}', prune["run"])
        prune_guard = "steps.cache-cas.outputs.hit != 'true'"
        self.assertEqual(prune["if"], f"{MAIN_REF} && {prune_guard}" if is_ci else prune_guard)
        save = self.assert_cache_save(steps, CAS_DIR, cas_key, prune,
                                      bootstrap_provenance=is_ci, main_only=is_ci)
        self.assertLess(steps.index(build), steps.index(prune))
        if is_ci:
            self.assertLess(steps.index(save), steps.index(handoff))
        else:
            self.assertLess(steps.index(handoff), steps.index(prune))
        summary = next(step for step in steps if step.get("name") == "Report cache hits")
        self.assertIn("mode=$MODE", summary["run"])
        self.assertIn("object_action_key=$OBJECT_ACTION_KEY", summary["run"])
        self.assertIn("bridge=$BRIDGE_ACTION_KEY", summary["run"])
        self.assertIn("runtime=$RUNTIME_ACTION_KEY", summary["run"])
        if is_ci:
            self.assertLess(steps.index(cas), steps.index(summary))
            self.assertLess(steps.index(summary), steps.index(build))
        else:
            self.assertLess(steps.index(cas), steps.index(summary))
            self.assertLess(steps.index(summary), steps.index(handoff))

    def assert_cache_save(self, steps, path, key, preparer, *,
                          bootstrap_provenance=False, main_only=False):
        run_path = path.replace("${{ runner.temp }}", "$RUNNER_TEMP")
        save = next(step for step in steps if "ghcr-save" in step.get("run", "")
                    and run_path in step["run"])
        self.assertIn("$CACHE_KEY", save["run"])
        condition = f"steps.{preparer['id']}.outcome == 'success'"
        if bootstrap_provenance:
            condition += (" && (steps.prebuilt.outcome == 'success' || "
                          "steps.restore-stage1-objects.outputs.hit == 'true')")
        self.assertEqual(save["if"], f"{MAIN_REF} && {condition}" if main_only else condition)
        self.assertLess(steps.index(preparer), steps.index(save))
        return save

    def assert_release_fetch(self, steps, target, *, host_tools=False):
        fetch, = (step for step in steps
                  if "scripts/fetch_toolchain_sdk.py" in step.get("run", "")
                  and ("--host-tools" in step["run"]) == host_tools)
        self.assertIn(f"--target {target}", fetch["run"])
        self.assertIn("--github-env", fetch["run"])
        self.assertEqual(fetch["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("if", fetch)
        return fetch

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_native_workflows_fetch_sdks_without_actions_cache(self):
        for workflow in ("ci", "nightly", "release"):
            jobs = load_workflow(WORKFLOWS / f"{workflow}.yml")["jobs"]
            for job, config in jobs.items():
                for step in config.get("steps", []):
                    if step.get("uses", "").startswith(("actions/cache@", "actions/cache/")):
                        with self.subTest(workflow=workflow, job=job, step=step.get("name")):
                            self.assertNotRegex(str(step["with"]), r"toolchain-sdk|kova-host-(?:clang|tools)")

        for workflow, fetch_targets in (
            ("ci", {
                "linux-x64-build": "linux-x86_64", "linux-x64-tests": "linux-x86_64",
                "linux-x64-extras": "linux-x86_64", "linux-x64-cold-seed": "linux-x86_64",
                "macos-arm64-build": "macos-arm64",
                "windows-x64-build": "windows-x86_64", "windows-x64-tests": "windows-x86_64",
            }),
            ("nightly", {
                "linux": '"$RELEASE_TARGET"', "linux-x64-cold-seed": '"$RELEASE_TARGET"',
                "macos-arm64": "macos-arm64", "windows-x64": "windows-x86_64",
            }),
            ("release", {"linux": '"$RELEASE_TARGET"', "macos-arm64": "macos-arm64",
                         "windows-x64": "windows-x86_64"}),
        ):
            jobs = load_workflow(WORKFLOWS / f"{workflow}.yml")["jobs"]
            for job, target in fetch_targets.items():
                with self.subTest(workflow=workflow, job=job):
                    steps = jobs[job]["steps"]
                    sdk = self.assert_release_fetch(steps, target)
                    fingerprint = next((step for step in steps if step.get("id") == "cache-keys"), None)
                    if fingerprint:
                        self.assertLess(steps.index(sdk), steps.index(fingerprint))
                        self.assertIn("ci_cache_helper.py native-keys", fingerprint["run"])
                        self.assertIn('--llvm-root "$LLVM_ROOT"', fingerprint["run"])
                        self.assertIn("--linkage", fingerprint["run"])

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_ci_and_nightly_fetch_trimmed_posix_host_tools(self):
        for workflow, host_targets in (
            ("ci", dict.fromkeys(
                ("linux-x64-build", "linux-x64-tests", "linux-x64-extras", "linux-x64-cold-seed", "macos-arm64-build"),
                '"$HOST_TOOLS_TARGET"',
            )),
            ("nightly", {"linux": '"$RELEASE_TARGET"', "linux-x64-cold-seed": '"$RELEASE_TARGET"',
                         "macos-arm64": "macos-arm64"}),
        ):
            path = WORKFLOWS / f"{workflow}.yml"
            workflow_text = path.read_text(encoding="utf-8")
            self.assertNotIn("llvm/llvm-project/releases", workflow_text)
            self.assertNotIn("apt.llvm.org", workflow_text)
            self.assertNotRegex(workflow_text, r"brew (?:install|--prefix) [^\n]*\b(?:llvm|lld)\b")
            jobs = load_workflow(path)["jobs"]
            for job, target in host_targets.items():
                with self.subTest(workflow=workflow, job=job):
                    steps = jobs[job]["steps"]
                    host = self.assert_release_fetch(steps, target, host_tools=True)
                    sdk = next(step for step in steps
                               if "scripts/fetch_toolchain_sdk.py --target" in step.get("run", ""))
                    self.assertLess(steps.index(host), steps.index(sdk))
                    if job.startswith("linux"):
                        runtime = next(step for step in steps
                                       if "scripts/ci_setup_musl_clang_runtime.sh" in step.get("run", ""))
                        self.assertLess(steps.index(sdk), steps.index(runtime))
                        expected_arch = "x86_64" if workflow == "ci" else '"${RELEASE_TARGET#linux-}"'
                        self.assertTrue(runtime["run"].endswith(expected_arch))

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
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
                    save = next(s for s in steps if s.get("name") == "Save the C/C++ object cache")
                    config = next(s for s in steps if s.get("name") == f"Configure {launcher}")
                    build = next(s for s in steps if s.get("name") == "Configure and build")
                    handoff = next(s for s in steps if s.get("name") in (
                        "Pack the CTest inputs",
                        "Test Stage-1, external std imports, and native libraries",
                    ))
                    keys = next(s for s in steps if s.get("id") == "cache-keys")
                    self.assertIn("ci_cache_helper.py native-keys", keys["run"])
                    self.assertIn("--explain", keys["run"])
                    self.assertEqual(cache["uses"], "actions/cache/restore@v5")
                    self.assertEqual(cache["id"], "restore-objects")
                    self.assertEqual(cache["with"]["path"], OBJECT_DIR)
                    self.assertEqual(
                        cache["with"]["key"],
                        "${{ steps.cache-keys.outputs.object_action_key }}",
                    )
                    self.assertEqual(cache["with"]["restore-keys"], prefix)
                    self.assertEqual(save["uses"], "actions/cache/save@v5")
                    self.assertEqual(save["with"]["path"], OBJECT_DIR)
                    self.assertEqual(save["with"]["key"], cache["with"]["key"])
                    guard = "steps.restore-objects.outputs.cache-hit != 'true'"
                    self.assertEqual(save["if"], f"{MAIN_REF} && {guard}" if workflow == "ci" else guard)
                    self.assertIs(save["continue-on-error"], True)
                    self.assertEqual(config["env"][f"{launcher.upper()}_DIR"], OBJECT_DIR)
                    self.assertLess(steps.index(cache), steps.index(config))
                    self.assertLess(steps.index(config), steps.index(build))
                    self.assertLess(steps.index(build), steps.index(save))
                    self.assertLess(steps.index(save), steps.index(handoff))
                    self.assertFalse(any(
                        step.get("uses") == "actions/cache@v5"
                        and step.get("with", {}).get("path") == OBJECT_DIR
                        for step in steps
                    ))
                    for lang in ("C", "CXX"):
                        self.assertIn(f"-DCMAKE_{lang}_COMPILER_LAUNCHER={launcher}", build["run"])

    def test_ci_preserves_gates_and_wires_all_platforms(self):
        workflow = load_workflow(WORKFLOWS / "ci.yml")
        self.assertEqual(workflow["on"]["merge_group"]["types"], ["checks_requested"])
        jobs = workflow["jobs"]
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
                self.assertNotIn("-DKEEL_PREBUILT_RUNTIME_DIR=", build["run"])
                self.assertIn("-DKEEL_CACHE_STAGE1_OBJECTS=ON", build["run"])
                self.assertIn("-DKEEL_PREBUILT_STAGE1_OBJECTS=", build["run"])
                self.assertIn("-DKEEL_PREBUILT_RUNTIME_CORE_DIR=", build["run"])
                self.assertIn("-DKEEL_RUNTIME_CORE_PRODUCER_KEY=", build["run"])
                self.assertEqual(build["env"]["KEEL_CACHE_DIR"], "")
                self.assertEqual(build["env"]["KOVA_CACHE_STATS"], "1")
                if os_name != "windows":
                    self.assertIn('-DLLVM_DIR="$LLVM_ROOT/lib/cmake/llvm"', build["run"])
                    self.assertIn('-DLLD_DIR="$LLVM_ROOT/lib/cmake/lld"', build["run"])
                if os_name == "linux":
                    self.assertNotIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", build["run"])
                    self.assertNotIn("-DKEEL_SHARED_LLVM_BRIDGE=ON", build["run"])
                    self.assertIn("-DKOVA_STATIC_TOOLCHAIN=ON", build["run"])
                    self.assertIn('-DKOVA_MUSL_SYSROOT="$KOVA_MUSL_SYSROOT"', build["run"])
                    self.assertIn("-DKEEL_NATIVE_SANITIZER_TESTS=ON", build["run"])
                    self.assertIn("-DKEEL_LINUX_CI_TEST_SHARDS=ON", build["run"])
                    extras = jobs["linux-x64-extras"]
                    self.assertNotIn("strategy", extras)
                    discovery = next(step for step in extras["steps"] if
                                     step.get("name") == "Run discovered pure-Kova test suites")
                    self.assertEqual(
                        discovery["run"],
                        'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
                        '--parallel 4 --timeout 300',
                    )
                    self.assertFalse(any("verify_stage1_parity.sh" in step.get("run", "")
                                         for step in extras["steps"]))
                if os_name == "macos":
                    self.assertEqual(job["env"]["CMAKE_OSX_DEPLOYMENT_TARGET"], "13.0")
                    self.assertIn("-DCMAKE_OSX_DEPLOYMENT_TARGET=$CMAKE_OSX_DEPLOYMENT_TARGET", build["run"])
                    discovery = next(step for step in steps if
                                     step.get("name") == "Run discovered pure-Kova test suites")
                    self.assertEqual(
                        discovery["run"],
                        'python3 scripts/discover_kova_tests.py --compiler "$BUILD_DIR/kova" '
                        "--force-parallel --parallel 3 --timeout 300",
                    )

    def test_ci_saves_shared_bridge_only_after_its_abi_test(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        key = "${{ steps.cache-keys.outputs.bridge_shared_action_key }}"
        for platform in ("macos-arm64", "windows-x64"):
            with self.subTest(platform=platform):
                job = jobs[f"{platform}-build"]
                self.assertEqual(job["env"]["CACHE_LINKAGE"], "shared-bridge")
                steps = job["steps"]
                self.assert_cache_layers(steps, ("bridge-shared",))
                by_id = {step["id"]: step for step in steps if "id" in step}
                build = next(step for step in steps if step.get("name") == "Configure and build")
                abi = next(step for step in steps if step.get("name") == "Test LLVM bridge ABI")
                self.assertIn("-DKOVA_STATIC_TOOLCHAIN=OFF -DKEEL_SHARED_LLVM_BRIDGE=ON", build["run"])
                self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", build["run"])
                self.assertIn("--no-tests=error -R '^kova_llvm_bridge_abi_tests$'", abi["run"])
                self.assertIn("--tag \"$CACHE_KEY\"", by_id["cache-shared-bridge"]["run"])
                self.assertLess(steps.index(build), steps.index(abi))
                self.assertGreater(steps.index(by_id["stage-shared-bridge"]), steps.index(abi))
                for step_id in ("cache-shared-bridge", "restore-shared-bridge"):
                    self.assertEqual(by_id[step_id]["if"], "steps.restore-stage1-exe.outputs.hit != 'true'")
                self.assertEqual(
                    build["env"]["BRIDGE_LIB"],
                    "${{ steps.restore-stage1-exe.outputs.bridge_lib || steps.restore-shared-bridge.outputs.bridge_lib }}",
                )
                if platform == "windows-x64":
                    self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE_IMPLIB=$env:BRIDGE_IMPLIB", build["run"])
                    self.assertEqual(
                        build["env"]["BRIDGE_IMPLIB"],
                        "${{ steps.restore-stage1-exe.outputs.bridge_implib || steps.restore-shared-bridge.outputs.bridge_implib }}",
                    )

    def test_stage1_executable_cache_is_exact_and_limited_to_regular_builds(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        key = "${{ steps.cache-keys.outputs.stage1_exe_action_key }}"
        seed_key = "${{ steps.cache-keys.outputs.stage1_seed_exe_action_key }}"
        miss = "steps.restore-stage1-exe.outputs.hit != 'true'"
        for platform in ("linux-x64", "macos-arm64", "windows-x64"):
            with self.subTest(platform=platform):
                steps = jobs[f"{platform}-build"]["steps"]
                by_id = {step["id"]: step for step in steps if "id" in step}
                keys = by_id["cache-keys"]
                cache = by_id["cache-stage1-exe"]
                seed_cache = by_id["cache-stage1-seed-exe"]
                verify = by_id["restore-stage1-exe"]
                stage = by_id["stage-stage1-exe"]
                build = next(step for step in steps if step.get("name") == "Configure and build")
                abi = next(step for step in steps if step.get("name") == "Test LLVM bridge ABI")
                summary = next(step for step in steps if step.get("name") == "Report cache hits")
                self.assertIn("--stage1-seed-fallback", keys["run"])
                for restore, expected_key in ((cache, key), (seed_cache, seed_key)):
                    self.assertIn("ghcr-restore", restore["run"])
                    self.assertIn(expected_key, restore["env"]["CACHE_KEY"])
                self.assertEqual(seed_cache["if"], "steps.cache-stage1-exe.outputs.hit != 'true'")
                self.assertLess(steps.index(keys), steps.index(cache))
                self.assertLess(steps.index(cache), steps.index(seed_cache))
                self.assertLess(steps.index(seed_cache), steps.index(verify))
                self.assertLess(steps.index(verify), steps.index(by_id["setup-kova"]))
                self.assertIn(miss, by_id["setup-kova"]["if"])
                for step_id in ("cache-runtime-core", "restore-runtime-core"):
                    self.assertIn(miss, by_id[step_id]["if"])
                for layer in ("stage1-objects", "stage1-harness"):
                    for operation in ("cache", "restore"):
                        self.assertEqual(by_id[f"{operation}-{layer}"]["if"],
                                         "steps.cache-stage1-seed-exe.outputs.hit != 'true' || " + miss)
                self.assertEqual(
                    build["env"]["STAGE1_COMPILER"],
                    "${{ steps.restore-stage1-exe.outputs.stage1_compiler }}",
                )
                variable = "$env:STAGE1_COMPILER" if platform == "windows-x64" else "$STAGE1_COMPILER"
                self.assertIn(f"-DKEEL_PREBUILT_STAGE1_COMPILER={variable}", build["run"])
                self.assertIn("stage1_exe=$STAGE1_EXE", summary["run"])
                self.assertIn("HIT (exact)", summary["env"]["STAGE1_EXE"])
                self.assertIn("HIT (fallback)", summary["env"]["STAGE1_EXE"])
                self.assertIn("ci_cache_helper.py restore --layer stage1-exe", verify["run"])
                self.assertIn("--github-output", verify["run"])
                self.assertIn("steps.cache-stage1-seed-exe.outputs.hit == 'true'", verify["env"]["CACHE_KEY"])
                self.assertIn("--bridge-key", verify["run"])
                self.assertEqual(stage["if"], f"{MAIN_REF} && {miss}")
                self.assertEqual(stage["env"]["BRIDGE_KEY"], verify["env"]["BRIDGE_KEY"])
                self.assertIn("ci_cache_helper.py stage --layer stage1-exe", stage["run"])
                self.assertIn("--bridge-key", stage["run"])
                self.assertIn("steps.prebuilt.outcome == 'success'", stage["env"]["CACHE_KEY"])
                self.assertIn("steps.restore-stage1-objects.outputs.hit == 'true'", stage["env"]["CACHE_KEY"])
                for step in (verify, stage):
                    for expected_key in (key, seed_key):
                        self.assertIn(expected_key.removeprefix("${{ ").removesuffix(" }}"), step["env"]["CACHE_KEY"])
                save = self.assert_cache_save(
                    steps, f"{CACHE_DIR}/stage1-exe", "${{ steps.stage-stage1-exe.outputs.key }}", stage,
                    main_only=True,
                )
                self.assertLess(steps.index(build), steps.index(abi))
                self.assertLess(steps.index(abi), steps.index(stage))
                self.assertLess(steps.index(stage), steps.index(save))
                self.assertIn("--no-tests=error -R '^kova_llvm_bridge_abi_tests$'", abi["run"])
        self.assertNotIn("stage1-exe", str(jobs["linux-x64-cold-seed"]))
        for workflow in ("nightly.yml", "release.yml"):
            self.assertNotIn("stage1-exe", (WORKFLOWS / workflow).read_text(encoding="utf-8"))

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_cold_seed_gates_ci_and_remains_scheduled_nightly(self):
        name = "linux-x64-cold-seed"
        ci = load_workflow(WORKFLOWS / "ci.yml")
        nightly = load_workflow(WORKFLOWS / "nightly.yml")
        gate = ci["jobs"]["linux-x64"]
        self.assertIn("ci-escalation", gate["needs"])
        self.assertIn(name, gate["needs"])
        step = next(step for step in gate["steps"] if "COLD_SEED_RESULT" in step.get("env", {}))
        self.assertEqual(step["env"]["COLD_SEED_RESULT"], "${{ needs.linux-x64-cold-seed.result }}")
        self.assertIn("false:skipped:*|true:success:false|true:skipped:true", step["run"])
        ci_steps = ci["jobs"][name]["steps"]
        ci_cold = next(step for step in ci_steps
                       if step.get("name") == "Verify cold-seed bootstrap fixed point")
        restore = next(step for step in ci_steps if step.get("id") == "cold-seed-cache")
        path = "${{ runner.temp }}/kova-cold-seed-objects"
        self.assertEqual(restore["uses"], "actions/cache/restore@v5")
        self.assertEqual(restore["with"], {
            "path": path,
            "key": "kova-cold-seed-objects-v1-linux-x64-${{ github.sha }}",
            "restore-keys": "kova-cold-seed-objects-v1-linux-x64-",
        })
        save = next(step for step in ci_steps if step.get("uses") == "actions/cache/save@v5"
                    and step["with"]["path"] == path)
        self.assertEqual(save["if"], f"{MAIN_REF} && steps.cold-seed-cache.outputs.cache-hit != 'true'")
        self.assertEqual(save["with"]["key"], "${{ steps.cold-seed-cache.outputs.cache-primary-key }}")
        self.assertLess(ci_steps.index(restore), ci_steps.index(ci_cold))
        self.assertLess(ci_steps.index(ci_cold), ci_steps.index(save))
        self.assertIn("-DKOVA_STATIC_TOOLCHAIN=ON", ci_cold["run"])
        self.assertIn('-DKOVA_MUSL_SYSROOT="$KOVA_MUSL_SYSROOT"', ci_cold["run"])
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", ci_cold["run"])
        self.assertIn("verify_bootstrap.sh", ci_cold["run"])

        self.assertEqual(set(nightly["on"]), {"schedule", "workflow_dispatch"})
        self.assertIn("0 18 * * *", {entry["cron"] for entry in nightly["on"]["schedule"]})
        cold_steps = nightly["jobs"][name]["steps"]
        self.assertTrue({"stage0", "setup-kova", "prebuilt"}.isdisjoint(
            step.get("id") for step in cold_steps
        ))
        cold = next(step for step in cold_steps
                    if step.get("name") == "Verify cold-seed bootstrap fixed point")
        self.assertRegex(cold["run"], r"-DKOVA_PREBUILT_COMPILER=\s")
        self.assertRegex(cold["run"], r"-DKEEL_PREBUILT_STAGE1_COMPILER=\s")
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", cold["run"])
        self.assertIn("-DKOVA_STATIC_TOOLCHAIN=ON -DKEEL_SHARED_LLVM_BRIDGE=OFF", cold["run"])
        self.assertIn("verify_bootstrap.sh", cold["run"])
        self.assertEqual(cold["env"], {
            "KEEL_NO_CACHE": "1",
            "KEEL_CACHE_ACCEL": "0",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_CGU_CACHE": "0",
        })

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_retains_full_stage1_parity(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        for platform in ("linux", "macos-arm64"):
            with self.subTest(platform=platform):
                self.assertTrue(any("verify_stage1_parity.sh" in step.get("run", "")
                                    and "--gate=all" in step["run"] for step in jobs[platform]["steps"]))

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_publish_binds_manifest_jq_commit_argument(self):
        steps = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]["publish"]["steps"]
        publish = next(step for step in steps
                       if step.get("name") == "Publish the dated, semver, and rolling nightly releases")
        run = publish["run"]
        self.assertIn('--arg commit "$SOURCE_COMMIT"', run)
        self.assertIn(".source_commit == $commit", run)
        for expression in re.findall(r"'([^']*)'", run, re.DOTALL):
            with self.subTest(expression=expression):
                self.assertNotIn("$SOURCE_COMMIT", expression)

    def test_platform_shards_consume_one_build_and_only_restore_caches(self):
        jobs = load_workflow(WORKFLOWS / "ci.yml")["jobs"]
        expected = {
            "linux-x64": 2,
            "windows-x64": 3,
        }
        for platform, count in expected.items():
            with self.subTest(platform=platform):
                build_id = f"{platform}-build"
                build = jobs[build_id]
                shards = jobs[f"{platform}-tests"]
                self.assertEqual(shards["strategy"], {
                    "fail-fast": False, "matrix": {"shard": list(range(1, count + 1))},
                })
                consumers = [shards]
                if platform == "linux-x64":
                    extras = jobs[f"{platform}-extras"]
                    self.assertNotIn("strategy", extras)
                    consumers.append(extras)
                upload = next(step for step in build["steps"] if "upload-artifact" in step.get("uses", ""))
                self.assertEqual(upload["with"]["name"], "${{ github.job }}-ctest")
                toolchain_scripts = (
                    "scripts/fetch_toolchain_sdk.py", "scripts/ci_setup_musl_clang_runtime.sh",
                )
                build_toolchain = [step for step in build["steps"]
                                   if any(script in step.get("run", "") for script in toolchain_scripts)]
                for job in consumers:
                    self.assertEqual(job["needs"], ["ci-escalation", build_id])
                    self.assertEqual(job["runs-on"], build["runs-on"])
                    self.assertEqual(job["env"]["BUILD_JOB"], build_id)
                    self.assertEqual(job["env"]["BUILD_DIR"], build["env"]["BUILD_DIR"])
                    steps = job["steps"]
                    self.assertEqual(
                        [step for step in steps
                         if any(script in step.get("run", "") for script in toolchain_scripts)],
                        build_toolchain,
                    )
                    download = next(step for step in steps if "download-artifact" in step.get("uses", ""))
                    self.assertEqual(download["with"]["name"], "${{ env.BUILD_JOB }}-ctest")
                    configure = next(step for step in steps
                                     if step.get("name") == "Configure the compiler cache")
                    self.assertNotIn("KEEL_GLOBAL_CACHE_DIR", configure.get("env", {}))
                    self.assertIn(
                        'export KEEL_GLOBAL_CACHE_DIR="$RUNNER_TEMP/kova-ci-cas"',
                        configure["run"],
                    )
                    self.assertIn(
                        'export CCACHE_DIR="$RUNNER_TEMP/kova-ci-objects"',
                        configure["run"],
                    )
                    self.assertIn('mkdir -p "$KEEL_GLOBAL_CACHE_DIR"', configure["run"])
                    restore = next(step for step in steps
                                   if step.get("name") == "Restore the build's compiler CAS")
                    self.assertIn("ghcr-restore", restore["run"])
                    self.assertIn("--fallback-tag", restore["run"])
                    self.assertFalse(any(step.get("uses", "").startswith("actions/cache/save@")
                                         for step in steps))
                    self.assertFalse(any(step.get("id") == "prune-cas" for step in steps))

        macos = jobs["macos-arm64-build"]
        self.assertIn("fromJSON('[\"self-hosted\",\"macOS\",\"ARM64\",\"kova-mq\"]')", macos["runs-on"])
        self.assertIn("'macos-15'", macos["runs-on"])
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

    def test_macos_self_hosted_cache_roots_are_persistent_and_lock_scoped(self):
        macos = load_workflow(WORKFLOWS / "ci.yml")["jobs"]["macos-arm64-build"]
        roots = next(step for step in macos["steps"]
                     if step.get("name") == "Configure macOS cache roots")
        self.assertEqual(roots["id"], "macos-cache-root")
        self.assertIn("RUNNER_ENVIRONMENT", roots["run"])
        self.assertIn('$HOME/.cache/kova-ci-runner/${RUNNER_NAME}', roots["run"])
        self.assertIn("shasum -a 256 toolchain-sdk.lock.json", roots["run"])
        self.assertIn("kova-toolchain-sdk-macos-arm64-$sdk_digest", roots["run"])
        fetch = next(step for step in macos["steps"]
                     if "fetch_toolchain_sdk.py --target macos-arm64" in step.get("run", ""))
        self.assertIn("$KOVA_CI_MACOS_SDK_ROOT", fetch["run"])
        self.assertIn("--reuse-existing", fetch["run"])

        restore_objects = next(step for step in macos["steps"] if step.get("id") == "restore-objects")
        self.assertIn("persistent_warm != 'true'", restore_objects["if"])
        cas = next(step for step in macos["steps"] if step.get("id") == "cache-cas")
        self.assertIn("persistent_warm != 'true'", cas["if"])
        self.assertIn("$KEEL_GLOBAL_CACHE_DIR", cas["run"])
        self.assertIn("--preserve-existing", cas["run"])

        test_cas = next(step for step in macos["steps"] if step.get("id") == "test-cas")
        self.assertIn("$KOVA_CI_MACOS_TEST_CAS", test_cas["run"])
        self.assertNotIn("rm -rf", test_cas["run"])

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
                    if step.get("name") == "Test Stage-1, external std imports, and native libraries")
        names = [f"test_{index}" for index in range(12)]
        golden = ["kova_stage1_golden_sentinels_1", "kova_stage1_golden_sentinels_2"]
        names.extend([*golden, "kova_cgu_codegen_tests"])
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
                    executed.extend(selected)
            self.assertCountEqual(executed, names)

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_keeps_bootstrap_fresh_on_all_platforms(self):
        workflow = load_workflow(WORKFLOWS / "nightly.yml")
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "0 18 * * *"}])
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

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_installs_stage0_from_bootstrap_lock(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        for name in ("linux", "macos-arm64", "windows-x64"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                by_id = {step["id"]: step for step in steps if "id" in step}
                stage0, setup, prebuilt = (by_id[key] for key in ("stage0", "setup-kova", "prebuilt"))
                self.assertIn('Path("bootstrap.lock")', stage0["run"])
                self.assertIn('print("version=" + lock["stage0_version"].removeprefix("v"))', stage0["run"])
                self.assertIn('bool(lock.get("linux_static_bootstrap_compatible", False))',
                              stage0["run"])
                self.assertIn('>> "$GITHUB_OUTPUT"', stage0["run"])
                self.assertEqual(setup["with"]["version"], "${{ steps.stage0.outputs.version }}")
                build = next(step for step in steps if step.get("name") == "Configure and build")
                indexes = [steps.index(step) for step in (stage0, setup, prebuilt, build)]
                self.assertEqual(indexes, sorted(indexes))
                self.assertEqual(build["env"]["PREBUILT_KOVA"], "${{ steps.prebuilt.outputs.kova }}")
                if name == "linux":
                    self.assertEqual(
                        build["env"]["LINUX_STATIC_COMPATIBLE"],
                        "${{ steps.stage0.outputs.linux_static_compatible }}",
                    )
                    self.assertEqual(
                        build["env"]["STAGE0_VERSION"],
                        "${{ steps.stage0.outputs.version }}",
                    )

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_linux_static_bootstrap_contract(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        steps = jobs["linux"]["steps"]
        stage0 = next(step for step in steps if step.get("id") == "stage0")
        build = next(step for step in steps if step.get("name") == "Configure and build")
        run = build["run"]
        self.assertIn(
            'print("linux_static_compatible=" +',
            stage0["run"],
        )
        self.assertIn(
            'bool(lock.get("linux_static_bootstrap_compatible", False))',
            stage0["run"],
        )
        self.assertEqual(
            build["env"]["LINUX_STATIC_COMPATIBLE"],
            "${{ steps.stage0.outputs.linux_static_compatible }}",
        )
        self.assertIn(
            '[[ "$LINUX_STATIC_COMPATIBLE" == "true" && -n "$PREBUILT_KOVA" ]]',
            run,
        )
        self.assertIn("-DKEEL_CACHE_STAGE1_OBJECTS=ON", run)
        self.assertIn("-DKEEL_PREBUILT_STAGE1_OBJECTS=", run)
        self.assertIn("-DKOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC=ON", run)
        self.assertRegex(
            run,
            r'timeout 30 "\$BUILD_DIR/kova" __internal_llvm_worker '
            r'"\$BUILD_DIR/\.nightly-missing-worker-probe"',
        )
        self.assertIn('[[ "$probe_status" -eq 69 ]]', run)
        self.assertIn("Bootstrap path: seed-gated", run)
        self.assertIn("Bootstrap path: seed-fallback", run)
        self.assertIn("Skipping prebuilt Linux static bootstrap for stage0", run)
        self.assertIn(
            "-DKEEL_BOOTSTRAP_FROM_SEED=ON -DKOVA_PREBUILT_COMPILER= -DKEEL_CACHE_STAGE1_OBJECTS=OFF",
            run,
        )

    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_setup_kova_skips_incompatible_linux_static_lock(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        gate = (
            "runner.os != 'Linux' || "
            "steps.stage0.outputs.linux_static_compatible == 'true'"
        )
        for name in ("linux", "macos-arm64", "windows-x64"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                by_id = {step["id"]: step for step in steps if "id" in step}
                setup = by_id["setup-kova"]
                prebuilt = by_id["prebuilt"]
                self.assertEqual(setup["if"], gate)
                self.assertIn("scripts/prepare_ci_kova.py", prebuilt["run"])
                self.assertEqual(prebuilt["if"], "steps.setup-kova.outcome == 'success'")
                self.assertLess(steps.index(by_id["stage0"]), steps.index(setup))
                self.assertLess(steps.index(setup), steps.index(prebuilt))

    def assert_nightly_bootstrap(self, job_name, preset, shell, shell_setup):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        build = next(step for step in jobs[job_name]["steps"] if step.get("name") == "Configure and build")
        for prebuilt, failures, expected_calls, exit_code in (
            (True, "", ("prebuilt:configure", "prebuilt:build"), 0),
            (False, "", ("seed:configure", "seed:build"), 0),
            (True, "prebuilt:configure", ("prebuilt:configure", "seed:configure", "seed:build"), 0),
            (True, "prebuilt:build", ("prebuilt:configure", "prebuilt:build", "seed:configure", "seed:build"), 0),
            (True, "prebuilt:configure seed:configure", ("prebuilt:configure", "seed:configure"), 1),
            (True, "prebuilt:configure seed:build", ("prebuilt:configure", "seed:configure", "seed:build"), 1),
        ):
            with self.subTest(job=job_name, prebuilt=prebuilt, failures=failures), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                build_dir = root / "build dir"
                calls_path = root / "calls.jsonl"
                fake_cmake = root / "cmake.py"
                fake_cmake.write_text(dedent('''\
                    import json, os, sys
                    from pathlib import Path

                    args = sys.argv[1:]
                    build_dir = Path(os.environ["BUILD_DIR"])
                    mode_file = build_dir / "mode"
                    existed = build_dir.exists()
                    if args[0] == "--preset":
                        mode = "seed" if "-DKEEL_BOOTSTRAP_FROM_SEED=ON" in args else "prebuilt"
                        stage = "configure"
                        build_dir.mkdir(exist_ok=True)
                        mode_file.write_text(mode)
                    else:
                        mode = mode_file.read_text()
                        stage = "build"
                    call = f"{mode}:{stage}"
                    with Path(os.environ["TEST_CALLS"]).open("a") as log:
                        print(json.dumps([call, args, existed]), file=log)
                    sys.exit(int(call in os.environ["TEST_FAILURES"].split()))
                '''), encoding="utf-8")
                compiler = str(root / "sdk dir/bin/kova") if prebuilt else ""
                env = {
                    **os.environ,
                    "TEST_PYTHON": sys.executable,
                    "TEST_CMAKE": str(fake_cmake),
                    "TEST_CALLS": str(calls_path),
                    "TEST_FAILURES": failures,
                    "BUILD_DIR": str(build_dir),
                    "PREBUILT_KOVA": compiler,
                    "BRIDGE_LIB": str(root / "cache dir/bridge.a") if prebuilt else "",
                    "RUNTIME_DIR": str(root / "cache dir/runtime") if prebuilt else "",
                    "GITHUB_WORKSPACE": tmp,
                    "KOVA_MUSL_SYSROOT": str(root / "musl sysroot"),
                    "LLVM_ROOT": str(root / "llvm sdk"),
                    "KEEL_VCPKG_TOOLCHAIN": str(root / "vcpkg sdk/toolchain.cmake"),
                    "VCPKG_INSTALLED_DIR": str(root / "vcpkg sdk"),
                }
                script = root / ("build.ps1" if job_name == "windows-x64" else "build.sh")
                script.write_text(shell_setup + build["run"], encoding="utf-8")
                result = subprocess.run([*shell, str(script)], cwd=root, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
                calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
                self.assertEqual(tuple(call for call, _, _ in calls), expected_calls)
                warning = (f"::warning::Prebuilt Kova bootstrap ({compiler}) failed; cleaning build dir "
                           "and falling back to KEEL_BOOTSTRAP_FROM_SEED=ON")
                self.assertEqual(result.stdout.count(warning), int("prebuilt:" in failures))

                prebuilt_args = [f"-DKOVA_PREBUILT_COMPILER={compiler}"]
                seed_args = ["-DKEEL_BOOTSTRAP_FROM_SEED=ON", "-DKOVA_PREBUILT_COMPILER="]
                common_args = []
                for call, args, existed in calls:
                    if call.endswith(":build"):
                        self.assertEqual(args, ["--build", str(build_dir)])
                        continue
                    self.assertFalse(existed, call)
                    self.assertEqual(args[:4], ["--preset", preset, "-B", str(build_dir)])
                    bootstrap_args = [arg for arg in args if arg.startswith((
                        "-DKOVA_PREBUILT_COMPILER=", "-DKOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC=",
                        "-DKEEL_BOOTSTRAP_FROM_SEED=",
                    ))]
                    self.assertCountEqual(bootstrap_args, prebuilt_args if call.startswith("prebuilt:") else seed_args)
                    common_args.append([arg for arg in args if arg not in bootstrap_args])
                    for setting in ("-DKOVA_STATIC_TOOLCHAIN=ON", f'-DLLVM_DIR={env["LLVM_ROOT"]}/lib/cmake/llvm',
                                    f'-DLLD_DIR={env["LLVM_ROOT"]}/lib/cmake/lld'):
                        self.assertIn(setting, args)
                    if prebuilt:
                        self.assertIn(f'-DKEEL_PREBUILT_LLVM_BRIDGE={env["BRIDGE_LIB"]}', args)
                        self.assertIn(f'-DKEEL_PREBUILT_RUNTIME_DIR={env["RUNTIME_DIR"]}', args)
                self.assertEqual(common_args[0], common_args[-1])

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_linux_static_bootstrap_gate_and_worker_probe(self):
        jobs = load_workflow(WORKFLOWS / "nightly.yml")["jobs"]
        build = next(
            step for step in jobs["linux"]["steps"]
            if step.get("name") == "Configure and build"
        )
        prebuilt_calls = ("prebuilt:configure", "prebuilt:build")
        seed_calls = ("seed:configure", "seed:build")
        cases = (
            (
                "admitted",
                "true",
                True,
                "",
                "",
                prebuilt_calls,
                ("prebuilt",),
                0,
                None,
                False,
            ),
            (
                "prebuilt-configure-fallback",
                "true",
                True,
                "prebuilt:configure",
                "",
                ("prebuilt:configure", *seed_calls),
                ("seed",),
                0,
                "build failed",
                False,
            ),
            (
                "prebuilt-build-fallback",
                "true",
                True,
                "prebuilt:build",
                "",
                (*prebuilt_calls, *seed_calls),
                ("seed",),
                0,
                "build failed",
                False,
            ),
            (
                "prebuilt-probe-fallback",
                "true",
                True,
                "",
                "prebuilt",
                (*prebuilt_calls, *seed_calls),
                ("prebuilt", "seed"),
                0,
                "worker self-exec probe failed",
                False,
            ),
            (
                "incompatible-prebuilt",
                "false",
                True,
                "",
                "",
                seed_calls,
                ("seed",),
                0,
                None,
                True,
            ),
            (
                "compatible-without-prebuilt",
                "true",
                False,
                "",
                "",
                seed_calls,
                ("seed",),
                0,
                None,
                False,
            ),
            (
                "fallback-seed-build-failure",
                "true",
                True,
                "seed:build",
                "prebuilt",
                (*prebuilt_calls, *seed_calls),
                ("prebuilt",),
                1,
                "worker self-exec probe failed",
                False,
            ),
            (
                "fallback-seed-probe-failure",
                "true",
                True,
                "",
                "prebuilt seed",
                (*prebuilt_calls, *seed_calls),
                ("prebuilt", "seed"),
                1,
                "worker self-exec probe failed",
                False,
            ),
            (
                "incompatible-seed-configure-failure",
                "false",
                True,
                "seed:configure",
                "",
                ("seed:configure",),
                (),
                1,
                None,
                True,
            ),
            (
                "incompatible-seed-build-failure",
                "false",
                True,
                "seed:build",
                "",
                seed_calls,
                (),
                1,
                None,
                True,
            ),
            (
                "incompatible-seed-probe-failure",
                "false",
                True,
                "",
                "seed",
                seed_calls,
                ("seed",),
                1,
                None,
                True,
            ),
        )
        for (
            label,
            compatible,
            prebuilt,
            failures,
            probe_failures,
            expected_calls,
            expected_probes,
            exit_code,
            warning_reason,
            notice_expected,
        ) in cases:
            with self.subTest(
                case=label,
                compatible=compatible,
                prebuilt=prebuilt,
                failures=failures,
                probe_failures=probe_failures,
            ), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                build_dir = root / "build dir"
                calls_path = root / "calls.jsonl"
                probes_path = root / "probes.jsonl"
                fake_cmake = root / "cmake.py"
                fake_kova = root / "fake_kova.py"
                fake_cmake.write_text(dedent('''\
                    import json, os, sys
                    from pathlib import Path

                    args = sys.argv[1:]
                    build_dir = Path(os.environ["BUILD_DIR"])
                    mode_file = build_dir / "mode"
                    existed = build_dir.exists()
                    if args[0] == "--preset":
                        mode = "seed" if "-DKEEL_BOOTSTRAP_FROM_SEED=ON" in args else "prebuilt"
                        stage = "configure"
                        build_dir.mkdir(exist_ok=True)
                        mode_file.write_text(mode)
                    else:
                        mode = mode_file.read_text()
                        stage = "build"
                        kova = build_dir / "kova"
                        kova.write_text(
                            '#!/bin/sh\\n'
                            'exec "$TEST_PYTHON" "$TEST_KOVA" "$@"\\n'
                        )
                        kova.chmod(0o755)
                    call = f"{mode}:{stage}"
                    with Path(os.environ["TEST_CALLS"]).open("a") as log:
                        print(json.dumps([call, args, existed]), file=log)
                    sys.exit(int(call in os.environ["TEST_FAILURES"].split()))
                '''), encoding="utf-8")
                fake_kova.write_text(dedent('''\
                    import json, os, sys
                    from pathlib import Path

                    build_dir = Path(os.environ["BUILD_DIR"])
                    mode = (build_dir / "mode").read_text()
                    request = Path(sys.argv[2])
                    with Path(os.environ["TEST_PROBES"]).open("a") as log:
                        print(json.dumps([
                            mode, sys.argv[1], str(request), request.exists(),
                        ]), file=log)
                    if mode in os.environ["TEST_PROBE_FAILURES"].split():
                        print("synthetic worker failure: " + mode, file=sys.stderr)
                        sys.exit(7)
                    sys.exit(69)
                '''), encoding="utf-8")
                compiler = str(root / "sdk dir/bin/kova") if prebuilt else ""
                env = {
                    **os.environ,
                    "TEST_PYTHON": sys.executable,
                    "TEST_CMAKE": str(fake_cmake),
                    "TEST_KOVA": str(fake_kova),
                    "TEST_CALLS": str(calls_path),
                    "TEST_PROBES": str(probes_path),
                    "TEST_FAILURES": failures,
                    "TEST_PROBE_FAILURES": probe_failures,
                    "BUILD_DIR": str(build_dir),
                    "PREBUILT_KOVA": compiler,
                    "LINUX_STATIC_COMPATIBLE": compatible,
                    "STAGE0_VERSION": "0.4.3",
                    "BRIDGE_LIB": str(root / "cache dir/bridge.a") if prebuilt else "",
                    "RUNTIME_DIR": str(root / "cache dir/runtime") if prebuilt else "",
                    "GITHUB_WORKSPACE": tmp,
                    "KOVA_MUSL_SYSROOT": str(root / "musl sysroot"),
                    "LLVM_ROOT": str(root / "llvm sdk"),
                }
                script = root / "build.sh"
                script.write_text(
                    'timeout() { shift; "$@"; }\n'
                    'cmake() { "$TEST_PYTHON" "$TEST_CMAKE" "$@"; }\n'
                    + build["run"],
                    encoding="utf-8",
                )
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", str(script)],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, exit_code, output)

                calls = [
                    json.loads(line)
                    for line in calls_path.read_text().splitlines()
                ]
                self.assertEqual(
                    tuple(call for call, _, _ in calls),
                    expected_calls,
                )
                prebuilt_args = (
                    "-DKEEL_CACHE_STAGE1_OBJECTS=ON",
                    "-DKEEL_PREBUILT_STAGE1_OBJECTS=",
                    f"-DKOVA_PREBUILT_COMPILER={compiler}",
                    "-DKOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC=ON",
                )
                seed_args = (
                    "-DKEEL_BOOTSTRAP_FROM_SEED=ON",
                    "-DKOVA_PREBUILT_COMPILER=",
                    "-DKEEL_CACHE_STAGE1_OBJECTS=OFF",
                )
                for call, args, existed in calls:
                    if call.endswith(":build"):
                        self.assertEqual(args, ["--build", str(build_dir)])
                        continue
                    self.assertFalse(existed, call)
                    self.assertEqual(
                        args[:4],
                        ["--preset", "linux-x64-release", "-B", str(build_dir)],
                    )
                    expected_args = prebuilt_args if call.startswith("prebuilt:") else seed_args
                    for argument in expected_args:
                        self.assertIn(argument, args, call)

                probes = [
                    json.loads(line)
                    for line in probes_path.read_text().splitlines()
                ] if probes_path.exists() else []
                self.assertEqual(tuple(probe[0] for probe in probes), expected_probes)
                for mode, command, request, existed in probes:
                    self.assertIn(mode, {"prebuilt", "seed"})
                    self.assertEqual(command, "__internal_llvm_worker")
                    self.assertEqual(
                        Path(request),
                        build_dir / ".nightly-missing-worker-probe",
                    )
                    self.assertFalse(existed)

                self.assertIn("Bootstrap path:", result.stdout)
                if warning_reason is None:
                    self.assertNotIn("::warning::Prebuilt Kova bootstrap", result.stdout)
                else:
                    warning = (
                        f"::warning::Prebuilt Kova bootstrap ({compiler}) failed "
                        f"({warning_reason}); cleaning build dir and falling back to "
                        "KEEL_BOOTSTRAP_FROM_SEED=ON"
                    )
                    self.assertEqual(result.stdout.count(warning), 1)
                notice = (
                    "::notice::Skipping prebuilt Linux static bootstrap for stage0 v0.4.3 "
                    "(linux_static_bootstrap_compatible=false); building cleanly from "
                    "KEEL_BOOTSTRAP_FROM_SEED=ON"
                )
                if notice_expected:
                    self.assertEqual(result.stdout.count(notice), 1)
                else:
                    self.assertNotIn(notice, result.stdout)
                if label == "admitted":
                    self.assertIn("Bootstrap path: prebuilt selected", result.stdout)
                elif warning_reason is not None:
                    self.assertIn("Bootstrap path: seed-fallback", result.stdout)
                else:
                    self.assertIn("Bootstrap path: seed-gated", result.stdout)
                if exit_code == 0:
                    self.assertIn(
                        "Stage-1 worker self-exec probe passed (exit 69).",
                        result.stdout,
                    )
                for mode in expected_probes:
                    if mode in probe_failures.split():
                        self.assertIn(
                            f"synthetic worker failure: {mode}",
                            result.stdout,
                        )
                        self.assertIn(
                            "expected exit 69, got 7",
                            result.stdout,
                        )

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_posix_bootstrap_fallback(self):
        self.assert_nightly_bootstrap(
            "macos-arm64", "macos-arm64-release", ["bash", "-e", "-o", "pipefail"],
            'cmake() { "$TEST_PYTHON" "$TEST_CMAKE" "$@"; }\n',
        )

    @unittest.skipUnless(shutil.which("pwsh"), "requires PowerShell")
    @unittest.skip("nightly platform jobs moved to the reusable _nightly-build workflow")
    def test_nightly_windows_bootstrap_fallback(self):
        self.assert_nightly_bootstrap(
            "windows-x64", "windows-x64-release", ["pwsh", "-NoProfile", "-File"],
            "$ErrorActionPreference = 'Stop'\nfunction cmake { & $env:TEST_PYTHON $env:TEST_CMAKE @args }\n",
        )


if __name__ == "__main__":
    unittest.main()
