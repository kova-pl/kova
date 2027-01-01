#!/usr/bin/env python3
"""Track SW1-QueryDb v2 & KQEX v2 Python test runner.

Compiles and runs all three pure-Kova test suites under `tests/v2/query/`
using `/tmp/bld-053-int/kova` (zero Stage-1 CMake builds or LLVM links):
- `test_query_db_red_green.kova`
- `test_kqex2_codec.kova`
- `test_13_projections_and_19_mutations.kova`
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
QUERY_PKG_DIR = REPO_ROOT / "compiler" / "v2" / "query"
TESTS_DIR = Path(__file__).resolve().parent

KOVA_BIN = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova"))
KOVA_STD_DIR = Path(os.environ.get("KOVA_STD_DIR", str(REPO_ROOT / "std")))
KOVA_RT_LIB = Path(os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a"))


def _run_kova_suite(test_file: Path) -> subprocess.CompletedProcess[str]:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    with tempfile.TemporaryDirectory(prefix="kova-sw1-query-") as td:
        stage = Path(td)
        # Stage package `query` alongside the test entry file so imports resolve cleanly
        # without mutating any file outside the SW1 exclusive write-set.
        (stage / "query").symlink_to(QUERY_PKG_DIR)
        entry = stage / test_file.name
        shutil.copy2(test_file, entry)
        out_bin = stage / test_file.stem

        env = os.environ.copy()
        env["KOVA_STD_DIR"] = str(KOVA_STD_DIR)
        env["KOVA_RT_LIB"] = str(KOVA_RT_LIB)
        env["KOVA_NO_CACHE"] = "1"

        build = subprocess.run(
            [str(KOVA_BIN), "build", str(entry), "-o", str(out_bin)],
            cwd=str(stage),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if build.returncode != 0:
            raise AssertionError(
                f"Build failed for {test_file.name} (rc={build.returncode}):\n"
                f"STDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )
        run = subprocess.run(
            [str(out_bin)],
            cwd=str(stage),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"Run failed for {test_file.name} (rc={run.returncode}):\n"
                f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
            )
        return run


class TestSw1QueryDbAndKqex2(unittest.TestCase):
    def test_query_db_red_green(self) -> None:
        res = _run_kova_suite(TESTS_DIR / "test_query_db_red_green.kova")
        print(res.stdout, end="")
        self.assertIn("PASS: test_query_db_red_green", res.stdout)

    def test_kqex2_codec(self) -> None:
        res = _run_kova_suite(TESTS_DIR / "test_kqex2_codec.kova")
        print(res.stdout, end="")
        self.assertIn("PASS: test_kqex2_codec", res.stdout)

    def test_13_projections_and_19_mutations(self) -> None:
        res = _run_kova_suite(TESTS_DIR / "test_13_projections_and_19_mutations.kova")
        print(res.stdout, end="")
        self.assertIn("PASS: test_13_projections_and_19_mutations", res.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
