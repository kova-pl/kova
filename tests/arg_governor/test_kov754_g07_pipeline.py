#!/usr/bin/env python3
"""KOV-754 (G07): Compiler Pipeline Dynamic Budget + Real LLVM 23 `-Wl,--threads=` Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov754G07Pipeline(unittest.TestCase):
    def test_g07_kova_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in (
                "g00_baseline_contract.kova",
                "g01_config_policy.kova",
                "g03_pressure_sampler.kova",
                "g04_whole_profile_ledger.kova",
                "g05_feedback_controller.kova",
                "g06_recoverable_wal.kova",
                "g07_compiler_pipeline_adapter.kova",
            ):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov754_g07_pipeline.kova", pkg / "test_kov754_g07_pipeline.kova")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(pkg / "test_kov754_g07_pipeline.kova")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
