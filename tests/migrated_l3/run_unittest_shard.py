#!/usr/bin/env python3
"""Run one shard of a migrated L3 unittest suite."""

from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest


SUITE_MODULES = {
    "lint_check": "test_lint_check.py",
    "build_system": "test_build_system.py",
}
LINT_CACHE_ENV = {
    "KEEL_CACHE_DIR": "keel-cache",
    "KEEL_GLOBAL_CACHE_DIR": "keel-global-cache",
    "KEEL_LOCAL_CACHE_DIR": "keel-local-cache",
    "KOVA_CACHE_DIR": "kova-cache",
    "KOVA_GLOBAL_CACHE_DIR": "kova-global-cache",
    "KOVA_LOCAL_CACHE_DIR": "kova-local-cache",
}


class ShardError(Exception):
    """A discovery, selection, or configuration error."""


class TimedTextResult(unittest.TextTestResult):
    def startTest(self, test: unittest.case.TestCase) -> None:
        self._case_started = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test: unittest.case.TestCase) -> None:
        elapsed = time.perf_counter() - getattr(self, "_case_started", time.perf_counter())
        super().stopTest(test)
        self.stream.writeln(f"  elapsed {elapsed:.3f}s: {test.id()}")


def shard_spec(value: str) -> tuple[int, int]:
    try:
        index_text, count_text = value.split("/", 1)
        index = int(index_text)
        count = int(count_text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("expected SHARD/COUNT, for example 1/4") from None
    if index < 1 or count < 1:
        raise argparse.ArgumentTypeError("shard index and count must be positive")
    if index > count:
        raise argparse.ArgumentTypeError("shard index must not exceed the shard count")
    return index, count


def load_suite_module(suite: str) -> tuple[object, str]:
    module_name = Path(SUITE_MODULES[suite]).stem
    module_path = Path(__file__).resolve().with_name(SUITE_MODULES[suite])
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ShardError(f"cannot load test module: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        raise ShardError(f"cannot load test module {module_path}: {error}") from error
    return module, module_name


def flatten_tests(suite: unittest.TestSuite) -> list[unittest.case.TestCase]:
    tests: list[unittest.case.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            tests.extend(flatten_tests(item))
        elif isinstance(item, unittest.case.TestCase):
            tests.append(item)
        else:
            raise ShardError(f"test loader returned an unsupported item: {item!r}")
    return tests


def discover_tests(module: object) -> list[unittest.case.TestCase]:
    loaded = unittest.defaultTestLoader.loadTestsFromModule(module)
    tests = flatten_tests(loaded)
    by_id: dict[str, unittest.case.TestCase] = {}
    for test in tests:
        identifier = test.id()
        if identifier in by_id:
            raise ShardError(f"duplicate test id: {identifier}")
        if type(test).__name__ in {"_FailedTest", "ModuleImportFailure"}:
            raise ShardError(f"test loader error: {identifier}")
        by_id[identifier] = test
    if not tests:
        raise ShardError("test discovery selected no cases")
    return sorted(tests, key=lambda test: test.id())


def is_decorator_skipped(test: unittest.case.TestCase) -> bool:
    method = getattr(type(test), test._testMethodName, None)
    return bool(
        getattr(test, "__unittest_skip__", False)
        or getattr(type(test), "__unittest_skip__", False)
        or getattr(method, "__unittest_skip__", False)
    )


def select_shard(
    suite: str, tests: list[unittest.case.TestCase], index: int, count: int
) -> list[unittest.case.TestCase]:
    shards: list[list[unittest.case.TestCase]] = [[] for _ in range(count)]
    if suite == "lint_check":
        runnable = [test for test in tests if not is_decorator_skipped(test)]
        skipped = [test for test in tests if is_decorator_skipped(test)]
        for position, test in enumerate(runnable):
            shards[position % count].append(test)
        for position, test in enumerate(skipped):
            shards[position % count].append(test)
    else:
        cache_tests = [test for test in tests if type(test).__name__ == "CacheCliTests"]
        shards[0].extend(cache_tests)
        for test in tests:
            if type(test).__name__ == "CacheCliTests":
                continue
            target = min(range(count), key=lambda shard: (len(shards[shard]), shard))
            shards[target].append(test)

    selected = shards[index - 1]
    if not selected:
        raise ShardError(f"shard {index}/{count} selected no cases for {suite}")
    return selected


def group_by_class(tests: list[unittest.case.TestCase]) -> list[unittest.case.TestCase]:
    class_order: list[type[unittest.case.TestCase]] = []
    groups: dict[type[unittest.case.TestCase], list[unittest.case.TestCase]] = {}
    for test in tests:
        test_class = type(test)
        if test_class not in groups:
            class_order.append(test_class)
            groups[test_class] = []
        groups[test_class].append(test)
    ordered: list[unittest.case.TestCase] = []
    for test_class in class_order:
        ordered.extend(sorted(groups[test_class], key=lambda test: test.id()))
    return ordered


def configure_private_temp(
    suite: str,
) -> tuple[tempfile.TemporaryDirectory | None, dict[str, str | None], str | None]:
    old_tempdir = tempfile.tempdir
    previous_env = {
        name: os.environ.get(name)
        for name in ("TMPDIR", "TMP", "TEMP", *LINT_CACHE_ENV)
    }
    parent_text = os.environ.get("KEEL_TEST_TMP_PARENT")
    if not parent_text:
        return None, previous_env, old_tempdir

    parent = Path(parent_text).expanduser().resolve()
    parent.mkdir(parents=True, exist_ok=True)
    private = tempfile.TemporaryDirectory(
        prefix="keel-unittest-shard-", dir=parent, ignore_cleanup_errors=(os.name == "nt")
    )
    private_path = Path(private.name).resolve()
    for name in ("TMPDIR", "TMP", "TEMP"):
        os.environ[name] = str(private_path)
    tempfile.tempdir = str(private_path)

    if suite == "lint_check":
        for name, relative in LINT_CACHE_ENV.items():
            if not os.environ.get(name):
                continue
            cache_root = private_path / "caches" / relative
            cache_root.mkdir(parents=True, exist_ok=True)
            os.environ[name] = str(cache_root)
    return private, previous_env, old_tempdir


def restore_private_temp(
    private: tempfile.TemporaryDirectory | None,
    previous_env: dict[str, str | None],
    old_tempdir: str | None,
) -> None:
    tempfile.tempdir = old_tempdir
    for name, value in previous_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    if private is not None:
        private.cleanup()


def configure_compiler(module: object, suite: str, compiler: Path) -> None:
    if not compiler.is_file():
        raise ShardError(f"compiler does not exist: {compiler}")
    if suite == "lint_check":
        module.COMPILER = module.canonical_path(compiler)
        module.BOOTSTRAP = ""
    else:
        module.COMPILER = compiler.expanduser().resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=sorted(SUITE_MODULES), required=True)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--shard", type=shard_spec, required=True)
    parser.add_argument("--list", action="store_true", dest="list_only")
    arguments = parser.parse_args(argv)
    index, count = arguments.shard

    private = None
    previous_env: dict[str, str | None] = {}
    old_tempdir = tempfile.tempdir
    try:
        private, previous_env, old_tempdir = configure_private_temp(arguments.suite)
        module, _module_name = load_suite_module(arguments.suite)
        configure_compiler(module, arguments.suite, arguments.compiler)
        selected = select_shard(
            arguments.suite, discover_tests(module), index, count
        )
        ordered = group_by_class(selected)
        if arguments.list_only:
            for test in ordered:
                print(test.id())
            return 0
        result = unittest.TextTestRunner(
            verbosity=2, resultclass=TimedTextResult
        ).run(unittest.TestSuite(ordered))
        return 0 if result.wasSuccessful() else 1
    except ShardError as error:
        print(f"{parser.prog}: error: {error}", file=sys.stderr)
        return 2
    finally:
        restore_private_temp(private, previous_env, old_tempdir)


if __name__ == "__main__":
    sys.exit(main())
