#!/usr/bin/env python3
"""Python test runner for Track SW3-Daemon Isolated JIT Services & Sandbox Hardening."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


WORKTREE = Path(__file__).resolve().parents[3]
TEST_DIR = Path(__file__).resolve().parent
KOVA_BIN = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova"))
KOVA_STD_DIR = Path(os.environ.get("KOVA_STD_DIR", str(WORKTREE / "std")))
KOVA_RT_LIB = Path(os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a"))
KOVA_BACKEND_RSP = Path(
    os.environ.get("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")
)


def _stage_and_run(entry: Path, expected_stdout: str) -> None:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    with tempfile.TemporaryDirectory(prefix="kova-sw3-jit-") as td_s:
        td = Path(td_s)
        (td / "src").mkdir(exist_ok=True)
        (td / "kova_sandbox").symlink_to(WORKTREE / "packages" / "kova_sandbox")
        (td / "v2_jit").symlink_to(WORKTREE / "compiler" / "v2" / "jit")
        (td / "mod.kova").write_text(
            'pub const mod_info = Mod {\n'
            '    name: "sw3_jit_test",\n'
            '    version: "0.5.3",\n'
            '    kova: "0.5.3",\n'
            '    paths: ["kova_sandbox", "v2_jit", "src", "mod.kova"],\n'
            '    capabilities: [],\n'
            '}\n',
            encoding="utf-8",
        )
        (td / "src" / "main.kova").write_text(entry.read_text(encoding="utf-8"), encoding="utf-8")
        out_bin = td / entry.stem
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(WORKTREE)
        env["KOVA_STD_DIR"] = str(KOVA_STD_DIR)
        env["KOVA_RT_LIB"] = str(KOVA_RT_LIB)
        if KOVA_BACKEND_RSP.is_file():
            env.setdefault("KOVA_BACKEND_RSP", str(KOVA_BACKEND_RSP))

        build = subprocess.run(
            [str(KOVA_BIN), "build", "src/main.kova", "-o", str(out_bin)],
            cwd=str(td),
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        if build.returncode != 0:
            raise AssertionError(
                f"build failed for {entry}:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )

        run = subprocess.run(
            [str(out_bin)],
            cwd=str(td),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"run failed for {entry}:\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
            )
        if expected_stdout not in run.stdout:
            raise AssertionError(
                f"missing {expected_stdout!r} in stdout for {entry}:\n{run.stdout}"
            )


def _build_and_run(cwd: Path, entry: Path, expected_stdout: str) -> None:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    with tempfile.TemporaryDirectory(prefix="kova-sw3-jit-") as td:
        out_bin = Path(td) / entry.stem
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(WORKTREE)
        env["KOVA_STD_DIR"] = str(KOVA_STD_DIR)
        env["KOVA_RT_LIB"] = str(KOVA_RT_LIB)
        if KOVA_BACKEND_RSP.is_file():
            env.setdefault("KOVA_BACKEND_RSP", str(KOVA_BACKEND_RSP))

        build = subprocess.run(
            [str(KOVA_BIN), "build", str(entry), "-o", str(out_bin)],
            cwd=str(cwd),
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        if build.returncode != 0:
            raise AssertionError(
                f"build failed for {entry}:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )

        run = subprocess.run(
            [str(out_bin)],
            cwd=str(cwd),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"run failed for {entry}:\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
            )
        if expected_stdout not in run.stdout:
            raise AssertionError(
                f"missing {expected_stdout!r} in stdout for {entry}:\n{run.stdout}"
            )


class Sw3JitServicesTest(unittest.TestCase):
    def test_existing_kova_sandbox_suite(self) -> None:
        sb_dir = WORKTREE / "packages" / "kova_sandbox" / "tests"
        _build_and_run(sb_dir, sb_dir / "src" / "main.kova", "kova_sandbox tests PASS")

    def test_sandbox_confinement_hardening(self) -> None:
        _stage_and_run(
            TEST_DIR / "test_sandbox_confinement.kova",
            "SW3 test_sandbox_confinement PASS",
        )

    def test_ctj2_protocol_and_pool(self) -> None:
        _stage_and_run(
            TEST_DIR / "test_ctj2_protocol_and_pool.kova",
            "SW3 test_ctj2_protocol_and_pool PASS",
        )

    def test_runner_krj2_and_khp2(self) -> None:
        _stage_and_run(
            TEST_DIR / "test_runner_krj2_and_khp2.kova",
            "SW3 test_runner_krj2_and_khp2 PASS",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
