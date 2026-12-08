#!/usr/bin/env python3
"""KOV-750 (G03): Linux `/proc/stat` & cgroup v2 Fast Probe Overhead + `--sanitize=mem` Test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov750G03Sampler(unittest.TestCase):
    def test_g03_host_probe_and_keelc_sanitize_mem(self) -> None:
        if sys.platform == "linux":
            t0 = time.monotonic_ns()
            stat_txt = Path("/proc/stat").read_text(encoding="utf-8")
            mem_txt = Path("/proc/meminfo").read_text(encoding="utf-8")
            elapsed_us = (time.monotonic_ns() - t0) / 1000.0
            self.assertTrue(stat_txt.startswith("cpu "))
            self.assertIn("MemAvailable:", mem_txt)
            self.assertLess(elapsed_us, 50000.0)
        elif sys.platform == "darwin":
            probe = subprocess.check_output(["sysctl", "-n", "hw.logicalcpu", "hw.memsize"], text=True)
            cpus, memory_bytes = map(int, probe.split())
            self.assertGreater(cpus, 0)
            self.assertGreater(memory_bytes, 0)

        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in ("g00_baseline_contract.keel", "g03_pressure_sampler.keel"):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov750_g03_sampler.keel", pkg / "test_kov750_g03_sampler.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov750_g03_sampler.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
