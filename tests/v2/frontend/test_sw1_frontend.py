#!/usr/bin/env python3
"""Runner for Kova 0.5.3 Compiler v2 Track SW1-Frontend verification tests."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova"))
KOVA_STD_DIR = Path(os.environ.get("KOVA_STD_DIR", str(ROOT / "std")))
KOVA_RT_LIB = Path(os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a"))

V2_SOURCES = [
    ROOT / "compiler/v2/diag/diagnostics.kova",
    ROOT / "compiler/v2/syntax/lexer.kova",
    ROOT / "compiler/v2/syntax/recovery.kova",
    ROOT / "compiler/v2/syntax/outline.kova",
    ROOT / "compiler/v2/sema/def_index.kova",
    ROOT / "compiler/v2/sema/effect_scc.kova",
    ROOT / "compiler/v2/sema/body_checker.kova",
]


def kova_env() -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_STD_DIR"] = str(KOVA_STD_DIR)
    env["KOVA_RT_LIB"] = str(KOVA_RT_LIB)
    return env


class TestSw1Frontend(unittest.TestCase):
    def _build_and_run(self, test_file: Path, expected_marker: str) -> None:
        with tempfile.TemporaryDirectory(prefix="sw1_frontend_") as tmp:
            proj = Path(tmp) / "proj"
            src_dir = proj / "src"
            src_dir.mkdir(parents=True)
            (proj / "kova.toml").write_text(
                '[package]\nname = "sw1_frontend_test"\nversion = "0.5.3"\n',
                encoding="utf-8",
            )
            for mod_path in V2_SOURCES:
                (src_dir / mod_path.name).symlink_to(mod_path)
            (src_dir / "main.kova").symlink_to(test_file)

            out_bin = Path(tmp) / test_file.stem
            build = subprocess.run(
                [
                    str(KOVA_BIN),
                    "build",
                    str(proj),
                    "-o",
                    str(out_bin),
                ],
                env=kova_env(),
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"kova build failed for {test_file.name}:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
            )
            run = subprocess.run(
                [str(out_bin)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                run.returncode,
                0,
                f"test binary failed for {test_file.name}:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
            )
            self.assertIn(expected_marker, run.stdout)

    def test_v2_modules_typecheck_cleanly(self) -> None:
        proc = subprocess.run(
            [str(KOVA_BIN), "check", *[str(p) for p in V2_SOURCES]],
            env=kova_env(),
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"kova check failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )

    def test_zero_legacy_typedhir_or_stage1_imports(self) -> None:
        for src in V2_SOURCES:
            text = src.read_text(encoding="utf-8")
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.startswith("import "):
                    self.assertNotIn("stage1.", stripped, f"legacy import in {src}")
                    self.assertNotIn("kova_hir", stripped, f"legacy HIR import in {src}")
                    self.assertNotIn("TypedHir", stripped, f"TypedHir import in {src}")

    def test_lexer_and_outline(self) -> None:
        self._build_and_run(
            ROOT / "tests/v2/frontend/test_lexer_and_outline.kova",
            "SW1_TEST_LEXER_AND_OUTLINE: PASS",
        )

    def test_sema_scc_and_body_check(self) -> None:
        self._build_and_run(
            ROOT / "tests/v2/frontend/test_sema_scc_and_body_check.kova",
            "SW1_TEST_SEMA_SCC_AND_BODY_CHECK: PASS",
        )

    def test_diag_determinism(self) -> None:
        self._build_and_run(
            ROOT / "tests/v2/frontend/test_diag_determinism.kova",
            "SW1_TEST_DIAG_DETERMINISM: PASS",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
