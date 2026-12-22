"""Tests for CI lane routing, cold-seed escalation and required checks."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_escalation.py"
sys.path.insert(0, str(SCRIPT.parent))

from ci_escalation import cold_seed_paths, match_paths
from configure_github_merge_queue import REQUIRED_CHECKS


class EscalationTests(unittest.TestCase):
    def run_cli(self, *args, cwd=ROOT, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--json", *args],
            cwd=cwd, text=True, capture_output=True, check=check,
        )

    def test_each_high_risk_path(self):
        for path in (
            "bootstrap/SEED_MANIFEST.txt",
            "bootstrap/nested/seed.bc",
            "compiler/target_abi.kova",
            "stage1/target_abi.kova",
            "scripts/ci_cache_helper.py",
            "scripts/check_rt_abi_parity.py",
            "CMakeLists.txt",
            "cmake/nested/runtime.cmake",
            "CMakePresets.json",
            ".github/workflows/ci.yml",
            "bootstrap.lock",
            "toolchain.lock",
            "scripts/bootstrap_lock.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(match_paths([path]), [path])

    def test_ordinary_paths_and_near_matches(self):
        self.assertEqual(match_paths([
            "std/http/wire.kova",
            "compiler/parser.kova",
            "docs/README.md",
            "tests/tooling/test_ci_cache_helper.py",
            "bootstrap-old/seed.bc",
            "cmake-tools/config.cmake",
            "vendor/CMakeLists.txt",
            "compiler/target_abi.kova.bak",
        ]), ["compiler/parser.kova", "compiler/target_abi.kova.bak"])
        result = self.run_cli("std/http/wire.kova", "compiler/parser.kova")
        self.assertEqual(json.loads(result.stdout), {
            "cold_seed": True, "matched_paths": ["compiler/parser.kova"], "reason": None,
        })
        pr = self.run_cli("--event-name", "pull_request", "compiler/foo.kova")
        self.assert_lane(pr, "fast_linux", cold_seed=False, matched=["compiler/foo.kova"])

    def test_paths_file_and_github_output(self):
        with tempfile.TemporaryDirectory() as temp:
            paths = Path(temp) / "paths"
            paths.write_text("cmake/with spaces.cmake\ndocs/README.md\nCMakeLists.txt\nCMakeLists.txt\n")
            output = Path(temp) / "output"
            output.write_text("existing=preserved\n")
            result = self.run_cli("--paths-file", str(paths), "--github-output", str(output))
            self.assertEqual(json.loads(result.stdout), {
                "cold_seed": True,
                "matched_paths": ["CMakeLists.txt", "cmake/with spaces.cmake"],
                "reason": None,
            })
            self.assertEqual(output.read_text(),
                             'existing=preserved\ncold_seed=true\n'
                             'matched_paths=["CMakeLists.txt", "cmake/with spaces.cmake"]\n')

    def test_github_output_escapes_newlines(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            self.run_cli("bootstrap/seed\ncold_seed=false", "--github-output", str(output))
            self.assertEqual(output.read_text(),
                             'cold_seed=true\nmatched_paths=["bootstrap/seed\\ncold_seed=false"]\n')

    def assert_lane(self, result, lane, *, cold_seed=False, matched=()):
        decision = json.loads(result.stdout)
        self.assertEqual(decision["lane"], lane)
        self.assertIs(decision["run_linux"], lane != "lightweight")
        self.assertIs(decision["run_macos"], lane == "full")
        self.assertIs(decision["run_windows"], lane == "full")
        self.assertIs(decision["cold_seed"], cold_seed)
        self.assertEqual(decision["matched_paths"], list(matched))
        return decision

    def test_non_pr_events_always_run_full_platforms(self):
        for event in ("merge_group", "push", "workflow_dispatch", "future_event"):
            for paths, cold in (
                (["docs/guide.md"], ()),
                (["compiler/parser.kova"], ()),
                (["scripts/setup_posix_static_llvm.sh"], ()),
                (["stage1/target_abi.kova", "compiler/target_abi.kova"],
                 ("compiler/target_abi.kova", "stage1/target_abi.kova")),
            ):
                with self.subTest(event=event, paths=paths):
                    expected_matched = tuple(match_paths(paths))
                    expected_cold = event in {"push", "workflow_dispatch"} or (
                        bool(cold_seed_paths(paths)) if event == "merge_group" else bool(expected_matched)
                    )
                    self.assert_lane(self.run_cli("--event-name", event, *paths),
                                     "full", cold_seed=expected_cold, matched=expected_matched)
            for fallback in ([], ["--fallback-escalate"]):
                with self.subTest(event=event, fallback=fallback):
                    expected_cold = event in {"merge_group", "push", "workflow_dispatch"} or bool(fallback)
                    self.assert_lane(self.run_cli("--event-name", event, "--git-diff", "..HEAD", *fallback),
                                     "full", cold_seed=expected_cold)

    def test_cache_warmer_selects_every_build_without_a_diff_base(self):
        # Reusable workflows inherit the caller's push or dispatch event.
        for event in ("workflow_call", "push", "workflow_dispatch"):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / "output"
                result = self.run_cli("--event-name", event, "--github-output", str(output))
                self.assert_lane(result, "full", cold_seed=event in {"push", "workflow_dispatch"})
                self.assertEqual(dict(line.split("=", 1) for line in output.read_text().splitlines()), {
                    "cold_seed": "true" if event in {"push", "workflow_dispatch"} else "false",
                    "matched_paths": "[]",
                    "lane": "full",
                    "run_linux": "true",
                    "run_macos": "true",
                    "run_windows": "true",
                })

    def test_pr_lightweight_allowlist_and_github_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "output"
            result = self.run_cli(
                "--event-name", "pull_request", "--github-output", str(output),
                "docs/guide.md", "contracts/v1/schema.json", "README.md", "CHANGELOG.md",
                "LICENSE-MIT", "CONTRIBUTING.md", "SECURITY.md", "scripts/audit_stage1_boundaries.py",
                "tests/tooling/test_std_core_boundaries.py", "tests/tooling/test_stage1_boundaries.py",
            )
            self.assert_lane(result, "lightweight")
            self.assertEqual(output.read_text(),
                             "cold_seed=false\nmatched_paths=[]\nlane=lightweight\n"
                             "run_linux=false\nrun_macos=false\nrun_windows=false\n")

    def test_std_units_changes_require_three_platforms(self):
        for path in ("std/http/wire.kova", "x/main.kova", "std/LICENSE.txt",
                     "tests/std_units/url/query_test.kova", "contracts/std_core_manifest.json",
                     "scripts/run_std_units.py"):
            with self.subTest(path=path):
                self.assert_lane(self.run_cli("--event-name", "pull_request", path), "full")

    def test_pr_code_and_unclassified_paths_use_fast_linux(self):
        for path in (
            "compiler/parser.kova", "rt/mem/main.kova",
            "runtime/main.kova", "tests/new_test.py", "scripts/helper.py", "benchmarks/test.kova",
            "scripts/audit_nested/ignored.py", "scripts/audit_inputs.json",
            "runtime/native/rt_carrier.c", ".github/workflows/ci.yml", "CMakeLists.txt",
            "bootstrap/stage1_seed.bc", "unclassified/root-file",
        ):
            with self.subTest(path=path):
                matched = match_paths([path])
                self.assert_lane(self.run_cli("--event-name", "pull_request", "docs/guide.md", path),
                                 "fast_linux", cold_seed=bool(cold_seed_paths([path])), matched=matched)

    def test_pr_previous_full_lane_paths_use_fast_linux(self):
        for path in (
            ".github/workflows/ci.yml", ".github/CODEOWNERS", "CMakeLists.txt", "CMakePresets.json",
            "cmake/sdk.cmake", "bootstrap/seed.bc",
            "scripts/fetch_toolchain_sdk.py", "scripts/setup_sdk.sh", "scripts/ci_escalation.py",
            "scripts/gen_backend_rsp.py", "scripts/native_sdk_pack.py", "scripts/verify_bootstrap.sh",
            "scripts/check_rt_abi_parity.py", "sdk/linux.lock", "native/llvm_bridge.cpp", "include/abi.h",
            "src/runtime/sys.c", "runtime/native/core.kova", "runtime/abi/core.kova", "runtime/sys/io.kova",
            "runtime/arch/arm64.kova", "rt/sys/io.kova", "rt/arch/arm64.kova", "compiler/backend/main.kova",
            "compiler/target_abi.kova", "stage1/target_abi.kova", "compiler/target_layout.kova",
            "compiler/host_macho_hotpatch.kova", "compiler/host_platform_macos.kova", "compiler/platform_io.kova",
            "editors/vscode/package.json", "unclassified/root-file",
        ):
            with self.subTest(path=path):
                matched = match_paths([path])
                self.assert_lane(self.run_cli(
                    "--event-name", "pull_request", "docs/guide.md", path,
                ), "fast_linux", cold_seed=bool(cold_seed_paths([path])), matched=matched)

    def test_toolchain_lockfile_changes_require_full_ci_and_cold_seed(self):
        for path in ("toolchain-sdk.lock.json", "toolchain-host-tools.lock.json"):
            with self.subTest(path=path):
                self.assert_lane(
                    self.run_cli("--event-name", "pull_request", "docs/guide.md", path),
                    "full", cold_seed=True, matched=[path],
                )

    def test_merge_group_cold_seed_is_path_gated_with_diff_fallback(self):
        ordinary = self.run_cli("--event-name", "merge_group", "docs/guide.md")
        self.assert_lane(ordinary, "full", cold_seed=False)
        compiler = self.run_cli("--event-name", "merge_group", "compiler/foo.kova")
        self.assert_lane(compiler, "full", cold_seed=False, matched=["compiler/foo.kova"])
        risky = self.run_cli("--event-name", "merge_group", "bootstrap/SEED_MANIFEST.txt")
        self.assert_lane(risky, "full", cold_seed=True, matched=["bootstrap/SEED_MANIFEST.txt"])
        fallback = self.run_cli("--event-name", "merge_group", "--git-diff", "..HEAD")
        self.assert_lane(fallback, "full", cold_seed=True)
        for path in ("compiler/foo.kova", "bootstrap.lock"):
            with self.subTest(path=path):
                pushed = self.run_cli("--event-name", "push", path)
                self.assert_lane(pushed, "full", cold_seed=True, matched=match_paths([path]))

    def test_git_diff_includes_rename_source_and_paths_with_spaces(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            self.init_repo(repo)
            (repo / "bootstrap").mkdir()
            (repo / "bootstrap/seed").write_text("seed\n")
            self.commit(repo)
            self.git(repo, "mv", "bootstrap/seed", "moved-seed")
            (repo / "bootstrap/seed extra").write_text("new seed\n")
            self.commit(repo)
            result = self.run_cli("--git-diff", "HEAD~1..HEAD", cwd=repo)
            self.assertEqual(json.loads(result.stdout)["matched_paths"],
                             ["bootstrap/seed", "bootstrap/seed extra"])

    def test_pr_platform_rename_checks_both_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            self.init_repo(repo)
            (repo / "docs").mkdir()
            (repo / "compiler").mkdir()
            (repo / "compiler/target_layout.kova").write_text("layout\n")
            self.commit(repo)
            self.git(repo, "mv", "compiler/target_layout.kova", "docs/layout.md")
            self.commit(repo)
            for diff in ("HEAD~1..HEAD", "HEAD..HEAD~1"):
                with self.subTest(diff=diff):
                    self.assert_lane(self.run_cli(
                        "--event-name", "pull_request", "--git-diff", diff, cwd=repo,
                    ), "fast_linux", cold_seed=False,
                    matched=["compiler/target_layout.kova"])

    def test_empty_zero_and_shallow_diff_bases(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            shallow = Path(temp) / "shallow"
            self.init_repo(repo)
            (repo / "README").write_text("base\n")
            self.commit(repo)
            base = self.git(repo, "rev-parse", "HEAD").strip()
            (repo / "CMakeLists.txt").write_text("high risk change\n")
            self.commit(repo)
            self.git(Path(temp), "clone", "-q", "--depth=1", repo.as_uri(), str(shallow))

            for revision in ("", "0" * 40, base):
                for escalate in (False, True):
                    with self.subTest(base=revision, escalate=escalate):
                        flags = ["--fallback-escalate"] if escalate else []
                        result = self.run_cli("--git-diff", f"{revision}..HEAD", *flags, cwd=shallow)
                        decision = json.loads(result.stdout)
                        self.assertIs(decision["cold_seed"], escalate)
                        self.assertEqual(decision["matched_paths"], [])
                        self.assertTrue(decision["reason"])
                        self.assertIn(decision["reason"], result.stderr)

            result = self.run_cli("--git-diff", f"{base}..missing-head", cwd=repo, check=False)
            self.assertNotEqual(result.returncode, 0)
            result = self.run_cli("--git-diff", f"{base}..missing-head", "--fallback-escalate", cwd=repo)
            self.assertTrue(json.loads(result.stdout)["cold_seed"])
            self.assertIn("could not compare Git commits", result.stderr)

    def test_pr_missing_diff_requires_cold_seed_even_without_fallback_flag(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            self.init_repo(repo)
            (repo / "README.md").write_text("base\n")
            self.commit(repo)
            for source in (
                (), ("--git-diff", "..HEAD"), ("--git-diff", f"{'0' * 40}..HEAD"),
                ("--git-diff", "missing-base..HEAD"), ("--git-diff", "HEAD..missing-head"),
                ("--paths-file", str(repo / "missing-paths")),
            ):
                for flags in ([], ["--fallback-escalate"]):
                    with self.subTest(source=source, flags=flags):
                        result = self.run_cli("--event-name", "pull_request", *flags, *source, cwd=repo)
                        decision = self.assert_lane(result, "fast_linux", cold_seed=True)
                        self.assertTrue(decision["reason"])
                        self.assertIn(decision["reason"], result.stderr)
            result = self.run_cli("--event-name", "pull_request", "--git-diff", "HEAD..HEAD", cwd=repo)
            self.assertIsNone(self.assert_lane(result, "fast_linux")["reason"])

    @staticmethod
    def git(repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    def init_repo(self, repo):
        repo.mkdir(exist_ok=True)
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.name", "CI Tests")
        self.git(repo, "config", "user.email", "ci-tests@example.com")

    def commit(self, repo):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", "Fixture commit")


def workflow_jobs(name):
    text = (ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
    if yaml is not None:
        return yaml.safe_load(text)["jobs"]
    jobs = text.split("\njobs:\n", 1)[1]
    return dict(re.findall(r"^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", jobs, re.M | re.S))


class WorkflowContractTests(unittest.TestCase):
    DRAFT_PR_ENV = "${{ github.event_name == 'pull_request' && github.event.pull_request.draft }}"
    PLATFORM_JOBS = {
        "linux-x64": ("build", "tests", "extras"),
        "macos-arm64": ("build",),
        "windows-x64": ("build", "tests"),
    }

    @classmethod
    def setUpClass(cls):
        cls.jobs = workflow_jobs("ci.yml")

    def test_ci_classifies_and_conditionally_runs_the_cold_seed_job(self):
        classifier = self.jobs["ci-escalation"]
        cold = self.jobs["linux-x64-cold-seed"]
        condition = ("inputs.warm_only != true && "
                     "(github.event_name != 'pull_request' || !github.event.pull_request.draft) "
                     "&& needs.ci-escalation.outputs.cold_seed == 'true'")
        outputs = {key: f"${{{{ steps.classify.outputs.{key} }}}}" for key in (
            "cold_seed", "lane", "run_linux", "run_macos", "run_windows",
        )}
        if yaml is None:
            for key, output in outputs.items():
                self.assertIn(f"{key}: {output}", classifier)
            self.assertIn("    needs: ci-escalation\n", cold)
            self.assertIn(f"    if: {condition}\n", cold)
        else:
            self.assertEqual(classifier["outputs"], outputs)
            self.assertEqual(cold["needs"], "ci-escalation")
            self.assertEqual(cold["if"], condition)
            classify = next(step for step in classifier["steps"] if step.get("id") == "classify")
            classifier = classify["run"]
            verify = next(s for s in cold["steps"] if s.get("name") == "Verify cold-seed bootstrap fixed point")
            self.assertEqual(workflow_jobs("nightly.yml")["nightly"]["uses"],
                             "./.github/workflows/_nightly-build.yml")
            nightly = workflow_jobs("_nightly-build.yml")["linux-x64-cold-seed"]
            nightly_verify = next(s for s in nightly["steps"] if s.get("name") == verify["name"])
            self.assertEqual(verify["env"], {**nightly_verify["env"], "KEEL_CGU_JOBS": "1"})
            for script in (verify["run"], nightly_verify["run"]):
                self.assertIn("-DKOVA_PREBUILT_COMPILER= -DKEEL_PREBUILT_STAGE1_COMPILER=", script)
                self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE= -DKEEL_BOOTSTRAP_FROM_SEED=ON", script)
                self.assertIn('bash scripts/verify_bootstrap.sh "$cold_build"', script)
            cold = verify["run"]

        self.assertIn('python3 scripts/ci_escalation.py --event-name "$GITHUB_EVENT_NAME" '
                      '--github-output "$GITHUB_OUTPUT"', classifier)
        self.assertRegex(classifier, r"pull_request\|merge_group\).*--fallback-escalate")
        self.assertIn("-DCMAKE_C_COMPILER_LAUNCHER=ccache", cold)
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", cold)
        self.assertIn("bash scripts/verify_bootstrap.sh", cold)

    def test_linux_compile_jobs_guard_against_oom(self):
        if yaml is None:
            self.skipTest("PyYAML is required to resolve shared workflow steps")

        for job, compile_name in (
            ("linux-x64-build", "Configure and build"),
            ("linux-x64-cold-seed", "Verify cold-seed bootstrap fixed point"),
        ):
            with self.subTest(job=job):
                steps = self.jobs[job]["steps"]
                names = [step.get("name") for step in steps]
                swap_index = names.index("Configure swap space on Linux runner")
                compile_index = names.index(compile_name)
                diagnostics_index = names.index("Report Linux memory and OOM diagnostics")
                self.assertLess(swap_index, compile_index)
                self.assertLess(compile_index, diagnostics_index)

                swap = steps[swap_index]["run"]
                setup, swapon, verification = swap.partition('sudo swapon "$swapfile"\n')
                self.assertTrue(swapon)
                self.assertIn("swapfile=/kova-swapfile", setup.splitlines())
                self.assertNotRegex(swap, r"!\s+-e\s+/swapfile\b")
                self.assertIn('"$swap_total" -lt 12582912', setup)
                self.assertIn("/proc/swaps", setup)
                self.assertRegex(
                    verification,
                    r'(?m)^swap_total_after=.*SwapTotal:.* /proc/meminfo.*\n'
                    r'free -h\nswapon --show\n'
                    r'if \[\[ "\$swap_total_after" -lt 12582912 \]\]; then\n'
                    r'(?: +.*\n)*? +exit 1$',
                )
                self.assertEqual(steps[compile_index]["env"]["KEEL_CGU_JOBS"], "1")
                diagnostics = steps[diagnostics_index]
                self.assertEqual(diagnostics["if"], "failure()")
                commands = diagnostics["run"].splitlines()
                self.assertIn("swapon --show || true", commands)
                self.assertIn("cat /sys/fs/cgroup/memory.events 2>/dev/null || true", commands)

    @staticmethod
    def run_gate(run, **env):
        return subprocess.run(["bash", "-euc", run], env={**os.environ, "IS_DRAFT_PR": "false", **env},
                              capture_output=True, text=True)

    def platform_gate_script(self, platform):
        if yaml is None:
            linux = self.jobs["linux-x64"]
            return textwrap.dedent(linux.split("run: &check-platform-results |\n", 1)[1]
                                   .split("\n\n", 1)[0])
        return self.jobs[platform]["steps"][0]["run"]

    def test_platform_summaries_require_the_selected_results(self):
        for platform, upstream in self.PLATFORM_JOBS.items():
            suffix = platform.split("-", 1)[0]
            gate = self.jobs[platform]
            needs = {"ci-escalation", *(f"{platform}-{job}" for job in upstream)}
            if suffix == "linux":
                needs.add("linux-x64-cold-seed")
            mappings = {
                "ESCALATION_RESULT": "${{ needs.ci-escalation.result }}",
                "IS_DRAFT_PR": self.DRAFT_PR_ENV,
                "LANE": "${{ needs.ci-escalation.outputs.lane }}",
                "RUN_PLATFORM": f"${{{{ needs.ci-escalation.outputs.run_{suffix} }}}}",
                "PLATFORM_RESULTS": " ".join(
                    f"{job}=${{{{ needs.{platform}-{job}.result }}}}" for job in upstream
                ),
            }
            if yaml is None:
                self.assertEqual(set(re.search(r"(?m)^    needs: \[(.+)\]$", gate)[1].split(", ")), needs)
                self.assertIn("    if: always() && inputs.warm_only != true\n", gate)
                self.assertIn("    runs-on: ubuntu-24.04\n", gate)
                flattened = re.sub(r"\s+", " ", gate.replace(">-", ""))
                for name, value in mappings.items():
                    self.assertIn(f"{name}: {value}", flattened)
                self.assertIn("run: *check-platform-results" if suffix != "linux"
                              else "run: &check-platform-results |", gate)
            else:
                self.assertEqual(set(gate["needs"]), needs)
                self.assertEqual(gate["if"], "always() && inputs.warm_only != true")
                self.assertEqual(gate["runs-on"], "ubuntu-24.04")
                step = gate["steps"][0]
                self.assertEqual(step["env"], mappings)
                self.assertNotIn("continue-on-error", step)
                self.assertNotIn("if", step)
            run = self.platform_gate_script(platform)

            def check(passes, results, *, event="merge_group", lane="full", required="true",
                      escalation="success"):
                result = self.run_gate(
                    run, GITHUB_JOB=platform, GITHUB_EVENT_NAME=event, LANE=lane, RUN_PLATFORM=required,
                    ESCALATION_RESULT=escalation,
                    PLATFORM_RESULTS=" ".join(f"{job}={status}" for job, status in results.items()),
                )
                self.assertEqual(result.returncode == 0, passes, result.stdout + result.stderr)
                if passes and required == "false":
                    self.assertIn("Platform skipped on pull_request fast/lightweight lane; "
                                  "enforced on merge_group", result.stdout)

            with self.subTest(platform=platform):
                success = dict.fromkeys(upstream, "success")
                skipped = dict.fromkeys(upstream, "skipped")
                check(True, success)
                check(True, success, event="pull_request")
                check(False, skipped, event="pull_request")
                check(True, skipped, event="pull_request", lane="lightweight", required="false")
                check(suffix != "linux", skipped, event="pull_request", lane="fast_linux", required="false")
                check(False, skipped, lane="lightweight", required="false")
                check(False, skipped, event="pull_request", lane="full", required="false")
                check(False, success, required="")
                check(False, {})
                for status in ("failure", "cancelled", "skipped", ""):
                    check(False, success, escalation=status)
                    check(False, skipped, event="pull_request", lane="lightweight",
                          required="false", escalation=status)
                    for job in upstream:
                        check(False, {**success, job: status})
                for job in upstream:
                    for status in ("success", "failure", "cancelled", ""):
                        check(False, {**skipped, job: status}, event="pull_request",
                              lane="lightweight", required="false")

    def test_draft_pr_platform_summaries_require_skipped_jobs(self):
        for platform, upstream in self.PLATFORM_JOBS.items():
            run = self.platform_gate_script(platform)
            for lane, required in (
                ("full", "true"),
                ("fast_linux", "true" if platform == "linux-x64" else "false"),
                ("lightweight", "false"),
            ):
                for status, escalation in (
                    ("skipped", "success"), ("skipped", "failure"), ("success", "success"),
                    ("failure", "success"), ("cancelled", "success"),
                ):
                    with self.subTest(platform=platform, lane=lane, status=status, escalation=escalation):
                        result = self.run_gate(
                            run, GITHUB_JOB=platform, GITHUB_EVENT_NAME="pull_request", LANE=lane,
                            RUN_PLATFORM=required, IS_DRAFT_PR="true", ESCALATION_RESULT=escalation,
                            PLATFORM_RESULTS=" ".join(f"{job}={status}" for job in upstream),
                        )
                        expected = (status, escalation) == ("skipped", "success")
                        self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)

    def test_linux_summary_requires_cold_seed_success_or_expected_skip(self):
        gate = self.jobs["linux-x64"]
        mappings = {
            "COLD_SEED_RESULT": "${{ needs.linux-x64-cold-seed.result }}",
            "COLD_SEED_REQUIRED": "${{ needs.ci-escalation.outputs.cold_seed }}",
            "IS_DRAFT_PR": self.DRAFT_PR_ENV,
        }
        if yaml is None:
            step = gate.split("      - name: Require any requested cold-seed verification\n", 1)[1]
            for name, value in mappings.items():
                self.assertIn(f"{name}: {value}", step)
            run = textwrap.dedent(step.split("        run: |\n", 1)[1])
        else:
            step = gate["steps"][1]
            self.assertEqual(step["env"], mappings)
            self.assertNotIn("if", step)
            self.assertNotIn("continue-on-error", step)
            run = step["run"]
        for draft in ("true", "false"):
            for required in ("true", "false", ""):
                for status in ("success", "failure", "cancelled", "skipped", ""):
                    with self.subTest(draft=draft, required=required, status=status):
                        result = self.run_gate(run, IS_DRAFT_PR=draft, COLD_SEED_REQUIRED=required,
                                               COLD_SEED_RESULT=status)
                        expected = (required, status) in (
                            ("true", "skipped" if draft == "true" else "success"), ("false", "skipped"),
                        )
                        self.assertEqual(result.returncode == 0, expected, result.stdout + result.stderr)

    def test_prebuilt_suites_runs_tooling_tests_independent_of_lane(self):
        prebuilt = self.jobs["prebuilt-suites"]
        if yaml is None:
            self.assertIn("    if: inputs.warm_only != true\n", prebuilt)
            self.assertNotRegex(prebuilt, r"(?m)^    needs:")
            run = prebuilt.split("      - name: Test CI routing and std core boundaries\n", 1)[1]
        else:
            self.assertEqual(prebuilt["if"], "inputs.warm_only != true")
            self.assertNotIn("needs", prebuilt)
            step = next(step for step in prebuilt["steps"]
                        if step.get("name") == "Test CI routing and std core boundaries")
            self.assertNotIn("if", step)
            run = step["run"]
        self.assertIn("tests/tooling/test_ci_escalation.py", run)
        self.assertIn("-f tests/tooling/test_std_core_boundaries.py", run)
        self.assertIn('python3 -B -m unittest -v "${tests[@]}"', run)

    def test_merge_queue_check_names_stay_intact(self):
        self.assertEqual(REQUIRED_CHECKS, (
            "linux-x64", "macos-arm64", "windows-x64",
            "prebuilt-suites (ubuntu-24.04)", "cpp-loc-guard",
        ))
        loc = workflow_jobs("cpp-loc-guard.yml")
        for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
            self.assertIn(job, self.jobs)
        self.assertIn("cpp-loc-guard", loc)
        if yaml is None:
            self.assertIn("runner: [ubuntu-24.04]", self.jobs["prebuilt-suites"])
            for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
                self.assertNotRegex(self.jobs[job], r"(?m)^    name:")
            self.assertNotRegex(loc["cpp-loc-guard"], r"(?m)^    name:")
        else:
            self.assertEqual(self.jobs["prebuilt-suites"]["strategy"]["matrix"], {
                "runner": ["ubuntu-24.04"],
            })
            for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
                self.assertEqual(self.jobs[job].get("name", job), job)
            self.assertEqual(loc["cpp-loc-guard"].get("name", "cpp-loc-guard"), "cpp-loc-guard")
