#!/usr/bin/env python3
"""KOV-752 (G05): Real-Time Feedback Controller `--sanitize=mem` Test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov752G05Controller(unittest.TestCase):
    def test_g05_keelc_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in (
                "g00_baseline_contract.keel",
                "g01_config_policy.keel",
                "g03_pressure_sampler.keel",
                "g04_whole_profile_ledger.keel",
                "g05_feedback_controller.keel",
            ):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov752_g05_controller.keel", pkg / "test_kov752_g05_controller.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov752_g05_controller.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
