"""Tests for path-based cold-seed escalation and its CI gate."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_escalation.py"
sys.path.insert(0, str(SCRIPT.parent))

from ci_escalation import match_paths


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
