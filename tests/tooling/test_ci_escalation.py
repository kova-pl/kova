"""Tests for path-based cold-seed escalation and its CI gate."""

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

from ci_escalation import match_paths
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
            "stage1/target_abi.keel",
            "scripts/ci_cache_helper.py",
            "scripts/check_rt_abi_parity.py",
            "CMakeLists.txt",
            "cmake/nested/runtime.cmake",
            "CMakePresets.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(match_paths([path]), [path])

    def test_ordinary_paths_and_near_matches(self):
        self.assertEqual(match_paths([
            "std/http/wire.keel",
            "stage1/parser.keel",
            "docs/README.md",
            "tests/tooling/test_ci_cache_helper.py",
            "bootstrap-old/seed.bc",
            "cmake-tools/config.cmake",
            "vendor/CMakeLists.txt",
            "stage1/target_abi.keel.bak",
        ]), [])
        result = self.run_cli("std/http/wire.keel", "stage1/parser.keel")
        self.assertEqual(json.loads(result.stdout), {
            "cold_seed": False, "matched_paths": [], "reason": None,
        })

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
    @classmethod
    def setUpClass(cls):
        cls.jobs = workflow_jobs("ci.yml")

    def test_ci_classifies_and_conditionally_runs_the_cold_seed_job(self):
        classifier = self.jobs["ci-escalation"]
        cold = self.jobs["linux-x64-cold-seed"]
        condition = "${{ needs.ci-escalation.outputs.cold_seed == 'true' }}"
        output = "${{ steps.classify.outputs.cold_seed }}"
        if yaml is None:
            self.assertIn(f"cold_seed: {output}", classifier)
            self.assertIn("    needs: ci-escalation\n", cold)
            self.assertIn(f"    if: {condition}\n", cold)
        else:
            self.assertEqual(classifier["outputs"]["cold_seed"], output)
            self.assertEqual(cold["needs"], "ci-escalation")
            self.assertEqual(cold["if"], condition)
            classify = next(step for step in classifier["steps"] if step.get("id") == "classify")
            classifier = classify["run"]
            verify = next(s for s in cold["steps"] if s.get("name") == "Verify cold-seed bootstrap fixed point")
            nightly = workflow_jobs("nightly.yml")["linux-x64-cold-seed"]
            nightly_verify = next(s for s in nightly["steps"] if s.get("name") == verify["name"])
            self.assertEqual(verify["env"], {**nightly_verify["env"], "KEEL_CGU_JOBS": "1"})
            self.assertEqual(verify["run"], nightly_verify["run"])
            cold = verify["run"]

        self.assertIn('python3 scripts/ci_escalation.py --github-output "$GITHUB_OUTPUT"', classifier)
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

    def test_linux_summary_has_all_dependencies_and_checks_for_skip(self):
        gate = self.jobs["linux-x64"]
        required = {"linux-x64-build", "linux-x64-tests", "linux-x64-extras",
                    "ci-escalation", "linux-x64-cold-seed"}
        if yaml is None:
            needs = re.search(r"(?m)^    needs: \[(.+)\]$", gate)
            self.assertIsNotNone(needs)
            self.assertEqual(set(needs[1].split(", ")), required)
            self.assertIn("    if: always()", gate)
            self.assertIn("needs.linux-x64-cold-seed.result", gate)
            self.assertIn("needs.ci-escalation.outputs.cold_seed", gate)
            run = gate.split("        run: |\n", 1)[1].split("\n\n", 1)[0]
        else:
            self.assertEqual(set(gate["needs"]), required)
            self.assertIn("always()", gate["if"])
            env = gate["steps"][0]["env"]
            self.assertEqual(env["COLD_SEED_RESULT"], "${{ needs.linux-x64-cold-seed.result }}")
            self.assertEqual(env["COLD_SEED_REQUIRED"], "${{ needs.ci-escalation.outputs.cold_seed }}")
            for job in required - {"linux-x64-cold-seed"}:
                self.assertIn(f"needs.{job}.result", env["REQUIRED_RESULTS"])
            run = gate["steps"][0]["run"]
        self.assertIn("false:skipped|true:success", run)

        bash = shutil.which("bash")
        if bash:
            for cold_required, result, other, passes in (
                ("false", "skipped", "success", True),
                ("true", "success", "success", True),
                ("true", "failure", "success", False),
                ("true", "cancelled", "success", False),
                ("true", "skipped", "success", False),
                ("false", "skipped", "failure", False),
                ("", "skipped", "success", False),
            ):
                with self.subTest(cold_required=cold_required, result=result, other=other):
                    check = subprocess.run([bash, "-euc", textwrap.dedent(run)], env={
                        **os.environ,
                        "REQUIRED_RESULTS": f"build=success tests={other} extras=success escalation=success",
                        "COLD_SEED_REQUIRED": cold_required,
                        "COLD_SEED_RESULT": result,
                    }, capture_output=True, text=True)
                    self.assertEqual(check.returncode == 0, passes, check.stdout + check.stderr)

    def test_merge_queue_check_names_stay_intact(self):
        self.assertEqual(REQUIRED_CHECKS, (
            "linux-x64", "macos-arm64", "windows-x64",
            "prebuilt-suites (ubuntu-24.04)", "prebuilt-suites (macos-15)", "cpp-loc-guard",
        ))
        loc = workflow_jobs("cpp-loc-guard.yml")
        for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
            self.assertIn(job, self.jobs)
        self.assertIn("cpp-loc-guard", loc)
        if yaml is None:
            self.assertIn("runner: [ubuntu-24.04, macos-15]", self.jobs["prebuilt-suites"])
            for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
                self.assertNotRegex(self.jobs[job], r"(?m)^    name:")
            self.assertNotRegex(loc["cpp-loc-guard"], r"(?m)^    name:")
        else:
            self.assertEqual(self.jobs["prebuilt-suites"]["strategy"]["matrix"], {
                "runner": ["ubuntu-24.04", "macos-15"],
            })
            for job in (*REQUIRED_CHECKS[:3], "prebuilt-suites"):
                self.assertEqual(self.jobs[job].get("name", job), job)
            self.assertEqual(loc["cpp-loc-guard"].get("name", "cpp-loc-guard"), "cpp-loc-guard")
