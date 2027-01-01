#!/usr/bin/env python3
"""SW1-Host acceptance runner: Compiler v2 Host, RequestScope & Lifecycle Spine."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[3]
HOST_DIR = REPO_ROOT / "compiler/v2/host"
TEST_DIR = REPO_ROOT / "tests/v2/host"
KOVA_BIN = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova")).resolve()
KOVA_STD_DIR = os.environ.get("KOVA_STD_DIR", str(REPO_ROOT / "std"))
KOVA_RT_LIB = os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a")

EXPECTED_HOST_FILES = [
    "config.kova",
    "budget.kova",
    "request_scope.kova",
    "worker_slot.kova",
    "supervisor.kova",
    "compiler_host.kova",
]

TEST_SUITES = [
    "test_admission_and_rollback.kova",
    "test_request_and_worker_fsm.kova",
    "test_supervisor_and_singleflight.kova",
]


class TestSw1Host(unittest.TestCase):
    def _run_kova_suite(self, test_file: str) -> None:
        with tempfile.TemporaryDirectory(prefix="sw1_host_") as tmp:
            pkg = Path(tmp) / "host"
            pkg.mkdir()
            for fname in EXPECTED_HOST_FILES:
                shutil.copy2(HOST_DIR / fname, pkg / fname)
            shutil.copy2(TEST_DIR / test_file, pkg / test_file)

            env = dict(
                os.environ,
                KOVA_STD_DIR=KOVA_STD_DIR,
                KOVA_RT_LIB=KOVA_RT_LIB,
                TMPDIR=str(Path(tempfile.gettempdir())),
            )
            r = subprocess.run(
                [str(KOVA_BIN), "test", str(pkg / test_file)],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{test_file} failed:\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")

    def test_zero_runtime_getenv_scatter(self) -> None:
        for fname in EXPECTED_HOST_FILES:
            path = HOST_DIR / fname
            self.assertTrue(path.exists(), f"missing {path}")
            src = path.read_text(encoding="utf-8")
            # Ignore comments when checking for runtime getenv calls.
            code_lines = [
                line for line in src.splitlines()
                if not line.lstrip().startswith("//")
            ]
            code = "\n".join(code_lines)
            self.assertIsNone(
                re.search(r"\bgetenv\s*\(", code),
                f"forbidden runtime getenv() call found in {fname}",
            )

    def test_admission_and_rollback(self) -> None:
        self._run_kova_suite("test_admission_and_rollback.kova")

    def test_request_and_worker_fsm(self) -> None:
        self._run_kova_suite("test_request_and_worker_fsm.kova")

    def test_supervisor_and_singleflight(self) -> None:
        self._run_kova_suite("test_supervisor_and_singleflight.kova")


if __name__ == "__main__":
    unittest.main(verbosity=2)
