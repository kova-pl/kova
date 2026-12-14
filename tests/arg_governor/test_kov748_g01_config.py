#!/usr/bin/env python3
"""KOV-748 (G01): TOML Schema Parsing + Pure-Kovar `--sanitize=mem` Policy Synthesis Test."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
from tests.stage_smoke_sources import stage_smoke_sources

KOVA_BIN = Path(os.environ.get("KOVA_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov748G01Config(unittest.TestCase):
    def test_g01_toml_examples_and_kova_sanitize_mem(self) -> None:
        u_cfg = tomllib.loads((REPO_ROOT / "contracts/arg-governor/g01_user_balanced.toml").read_text(encoding="utf-8"))
        p_cfg = tomllib.loads((REPO_ROOT / "contracts/arg-governor/g01_project_tighten.toml").read_text(encoding="utf-8"))
        self.assertEqual(u_cfg["schema_version"], 1)
        self.assertEqual(u_cfg["governor"]["mode"], "adaptive")
        self.assertEqual(u_cfg["admission"]["grant_policy"], "whole-profile")
        self.assertEqual(p_cfg["session"]["max_jobs"], 4)

        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            stage_smoke_sources(
                KOVA_BIN, pkg,
                REPO_ROOT / "compiler/arg_governor/g00_baseline_contract.kova",
                REPO_ROOT / "compiler/arg_governor/g01_config_policy.kova",
                REPO_ROOT / "tests/arg_governor/test_kov748_g01_config.kova",
            )
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(pkg / "test_kov748_g01_config.kova")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
