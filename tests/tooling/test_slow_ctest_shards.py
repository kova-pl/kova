"""Coverage and failure-mode checks for the slow CTest shard runner."""

from __future__ import annotations

from collections import Counter
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "tests/migrated_l3/run_unittest_shard.py"
MIGRATED = ROOT / "tests/migrated_l3"


def flatten(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    tests: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            tests.extend(flatten(item))
        else:
            tests.append(item)
    return tests


def discover_tests(path: Path) -> list[unittest.TestCase]:
    module_name = path.stem
    previous = sys.modules.get(module_name)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
        return flatten(unittest.defaultTestLoader.loadTestsFromModule(module))
    finally:
        sys.path.pop(0)
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous


def run_shard(
    runner: Path,
    suite: str,
    compiler: Path,
    shard: str,
    *,
    list_only: bool,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-B",
        str(runner),
        "--suite",
        suite,
        "--compiler",
        str(compiler),
        "--shard",
        shard,
    ]
    if list_only:
        command.append("--list")
    return subprocess.run(command, text=True, capture_output=True)


class SlowCtestShardsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="slow ctest shards ")
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def compiler(self) -> Path:
        compiler = self.root / "fake compiler"
        compiler.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        compiler.chmod(0o755)
        return compiler

    def listed(self, suite: str, count: int, compiler: Path) -> list[list[str]]:
        shards: list[list[str]] = []
        for shard in range(1, count + 1):
            result = run_shard(
                RUNNER, suite, compiler, f"{shard}/{count}", list_only=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            identifiers = [line for line in result.stdout.splitlines() if line]
            self.assertTrue(identifiers, f"{suite} shard {shard}/{count} is empty")
            shards.append(identifiers)
        return shards

    def test_lint_check_shards_cover_discovery_exactly_once(self) -> None:
        expected = discover_tests(MIGRATED / "test_lint_check.py")
        expected_ids = [test.id() for test in expected]
        skipped = {
            test.id()
            for test in expected
            if getattr(test, "__unittest_skip__", False)
            or getattr(type(test), "__unittest_skip__", False)
            or getattr(getattr(type(test), test._testMethodName, None),
                       "__unittest_skip__", False)
        }
        self.assertTrue(skipped)
        shards = self.listed("lint_check", 4, self.compiler())
        observed = [identifier for shard in shards for identifier in shard]
        self.assertEqual(Counter(observed), Counter(expected_ids))
        self.assertEqual(len(observed), len(set(observed)))
        self.assertTrue(skipped.issubset(observed))

    def test_build_system_shards_cover_discovery_and_keep_cache_cli_together(self) -> None:
        expected_ids = [test.id() for test in discover_tests(MIGRATED / "test_build_system.py")]
        shards = self.listed("build_system", 3, self.compiler())
        observed = [identifier for shard in shards for identifier in shard]
        self.assertEqual(Counter(observed), Counter(expected_ids))
        self.assertEqual(len(observed), len(set(observed)))
        cache_ids = {identifier for identifier in expected_ids
                     if ".CacheCliTests." in identifier}
        self.assertTrue(cache_ids)
        self.assertTrue(cache_ids.issubset(shards[0]))
        for shard in shards[1:]:
            self.assertFalse(cache_ids.intersection(shard))

    def test_invalid_arguments_fail(self) -> None:
        compiler = self.compiler()
        for shard in ("0/4", "5/4", "1/0", "not-a-shard"):
            with self.subTest(shard=shard):
                result = run_shard(
                    RUNNER, "lint_check", compiler, shard, list_only=True
                )
                self.assertNotEqual(result.returncode, 0)
        result = run_shard(RUNNER, "unknown", compiler, "1/4", list_only=True)
        self.assertNotEqual(result.returncode, 0)

    def test_failing_selected_case_exits_non_zero(self) -> None:
        runner = self.root / "runner copy.py"
        shutil.copy2(RUNNER, runner)
        module = self.root / "test_lint_check.py"
        module.write_text(
            "import unittest\n"
            "\n"
            "def canonical_path(path):\n"
            "    return str(path)\n"
            "\n"
            "class FailingTests(unittest.TestCase):\n"
            "    def test_selected_failure(self):\n"
            "        self.fail('intentional shard failure')\n",
            encoding="utf-8",
        )
        result = run_shard(
            runner, "lint_check", self.compiler(), "1/1", list_only=False
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("intentional shard failure", result.stderr)

    def test_runner_and_module_paths_may_contain_spaces(self) -> None:
        suite_dir = self.root / "space directory"
        suite_dir.mkdir()
        runner = suite_dir / "run_unittest_shard.py"
        shutil.copy2(RUNNER, runner)
        (suite_dir / "test_lint_check.py").write_text(
            "import unittest\n"
            "\n"
            "def canonical_path(path):\n"
            "    return str(path)\n"
            "\n"
            "class ListTests(unittest.TestCase):\n"
            "    def test_listed(self):\n"
            "        pass\n",
            encoding="utf-8",
        )
        result = run_shard(
            runner, "lint_check", self.compiler(), "1/1", list_only=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("test_lint_check.ListTests.test_listed", result.stdout)


if __name__ == "__main__":
    unittest.main()
