#!/usr/bin/env python3
"""DWU-024 acceptance tests for benchmark suite inventory and report ignore policy."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


sys.dont_write_bytecode = True

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
RUNNER_PATH = REPO_ROOT / "benchmarks" / "run_all_suites.py"
BENCHMARKS_DIR = REPO_ROOT / "benchmarks"
ROOT_IGNORE_PATH = REPO_ROOT / ".gitignore"
TRACKED_BASELINES = ("benchmarks/cross_lang/results.json", "benchmarks/cross_lang/results.md")


def load_orchestrator():
    spec = importlib.util.spec_from_file_location("dwu024_run_all_suites", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def git_ignored(paths: tuple[str, ...]) -> list[str]:
    # Evaluate repository rules without global excludes or .git/info/exclude.
    with tempfile.TemporaryDirectory(prefix="dwu024-ignore-") as temporary:
        isolated_root = Path(temporary)
        subprocess.run(
            ["git", "init", "--quiet", "--template=", str(isolated_root)],
            check=True,
            capture_output=True,
        )
        directories = {Path(".")}
        for path in paths:
            directories.update(Path(path).parents)
        for directory in directories:
            source = REPO_ROOT / directory / ".gitignore"
            if source.is_file():
                target = isolated_root / directory / ".gitignore"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        completed = subprocess.run(
            [
                "git", "-c", f"core.excludesFile={os.devnull}",
                "check-ignore", "--no-index", "--stdin",
            ],
            cwd=isolated_root,
            input="\n".join(paths) + "\n",
            text=True,
            capture_output=True,
            check=False,
        )
    if completed.returncode not in (0, 1):
        raise AssertionError(f"git check-ignore failed: {completed.stderr.strip()}")
    return [line for line in completed.stdout.splitlines() if line]


def git_tracked(paths: tuple[str, ...]) -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "--error-unmatch", *paths],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return []
    return [line for line in completed.stdout.splitlines() if line]


class BenchmarkInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.orchestrator = load_orchestrator()

    def test_b9_is_not_enumerated(self) -> None:
        names = [suite.name for suite in self.orchestrator.SUITES]
        self.assertNotIn("b9_ui_ssr_web", names)
        self.assertNotIn("b9_ui_ssr_web", self.orchestrator.SUITE_NAMES)
        self.assertNotIn("b9_ui_ssr_web", self.orchestrator.SUITE_BY_NAME)

        with self.assertRaises(ValueError):
            self.orchestrator.parse_suite_tokens("b9_ui_ssr_web")

    def test_b_reports_remain_eligible_for_publication(self) -> None:
        reports = [
            f"benchmarks/{folder.name}/results.{suffix}"
            for folder in BENCHMARKS_DIR.iterdir()
            if folder.is_dir() and folder.name.startswith("b")
            for suffix in ("json", "md")
        ]
        self.assertEqual(git_ignored(tuple(reports)), [])

        rules = {
            line.strip()
            for line in ROOT_IGNORE_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertFalse(
            [rule for rule in rules if "results" in rule.lower()],
            "benchmark result paths must not be covered by Git ignore rules",
        )

    def test_tracked_cross_lang_baselines_survive(self) -> None:
        self.assertEqual(sorted(git_tracked(TRACKED_BASELINES)), list(TRACKED_BASELINES))
        self.assertEqual(git_ignored(TRACKED_BASELINES), [])


class ReportPolicyRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="dwu024-policy-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "--quiet", "--template=")
        (self.root / ".gitignore").write_text("*.out\n", encoding="utf-8")
        self.reports = (
            "benchmarks/b7_json_string_cow/results.json",
            "benchmarks/b7_json_string_cow/results.md",
        )
        for path in (*self.reports, *TRACKED_BASELINES):
            report = self.root / path
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("{}\n", encoding="utf-8")
        self.git("add", "--force", *TRACKED_BASELINES)
        patches = mock.patch.multiple(
            sys.modules[__name__],
            REPO_ROOT=self.root,
            BENCHMARKS_DIR=self.root / "benchmarks",
            ROOT_IGNORE_PATH=self.root / ".gitignore",
        )
        patches.start()
        self.addCleanup(patches.stop)

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=self.root, text=True, capture_output=True, check=True,
        )

    def test_staged_canonical_pair_can_be_published(self) -> None:
        self.git("add", "--force", *self.reports)
        self.assertEqual(sorted(git_tracked(self.reports)), list(self.reports))
        BenchmarkInventoryTests().test_b_reports_remain_eligible_for_publication()

    def test_machine_local_excludes_do_not_change_policy(self) -> None:
        global_excludes = self.root / "global-excludes"
        global_excludes.write_text("results.*\n", encoding="utf-8")
        global_config = self.root / "global-config"
        self.git("config", "--file", str(global_config), "core.excludesFile", str(global_excludes))
        environment = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)})
        environment.start()
        self.addCleanup(environment.stop)
        (self.root / ".git/info").mkdir()
        info_exclude = self.root / ".git/info/exclude"
        for source in ("global", "info", "both"):
            with self.subTest(source=source):
                global_excludes.write_text(
                    "results.*\n" if source in ("global", "both") else "",
                    encoding="utf-8",
                )
                info_exclude.write_text(
                    "results.*\n" if source in ("info", "both") else "",
                    encoding="utf-8",
                )
                ignored = self.git("check-ignore", "--no-index", *self.reports, *TRACKED_BASELINES)
                self.assertEqual(
                    ignored.stdout.splitlines(), [*self.reports, *TRACKED_BASELINES],
                )
                self.assertEqual(git_ignored((*self.reports, *TRACKED_BASELINES)), [])
                BenchmarkInventoryTests().test_b_reports_remain_eligible_for_publication()
                BenchmarkInventoryTests().test_tracked_cross_lang_baselines_survive()

    def test_repository_rules_still_apply(self) -> None:
        for rule_path in (".gitignore", "benchmarks/.gitignore",
                          "benchmarks/b7_json_string_cow/.gitignore"):
            with self.subTest(rule_path=rule_path):
                ignore_file = self.root / rule_path
                original = ignore_file.read_text(encoding="utf-8") if ignore_file.exists() else None
                ignore_file.write_text("results.*\n", encoding="utf-8")
                try:
                    self.assertEqual(git_ignored(self.reports), list(self.reports))
                finally:
                    if original is None:
                        ignore_file.unlink()
                    else:
                        ignore_file.write_text(original, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
