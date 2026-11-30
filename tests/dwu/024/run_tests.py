#!/usr/bin/env python3
"""DWU-024 acceptance tests for benchmark suite inventory and report ignore policy."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest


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
    completed = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        cwd=REPO_ROOT,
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

    def test_generated_b_reports_follow_untracked_artifact_policy(self) -> None:
        reports = [
            f"benchmarks/{folder.name}/results.{suffix}"
            for folder in BENCHMARKS_DIR.iterdir()
            if folder.is_dir() and folder.name.startswith("b")
            for suffix in ("json", "md")
        ]
        for path in reports:
            self.assertEqual(git_tracked((path,)), [])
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


if __name__ == "__main__":
    unittest.main()
