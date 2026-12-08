#!/usr/bin/env python3
"""KOV-335 (C3): Unified CAS Quota, Lease Protection & `--sanitize=mem` E2E Verification."""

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


class TestKov335C3CasQuota(unittest.TestCase):
    def test_c3_keelc_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "compile_baseline"
            pkg.mkdir()
            for name in ("s0_perf_baseline.keel", "s1_bounded_emit_buf.keel", "c3_cas_quota_audit.keel"):
                shutil.copy2(REPO_ROOT / "compiler/compile_baseline" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/compile_baseline/test_kov335_c3_cas_quota.keel", pkg / "test_kov335_c3_cas_quota.keel")

            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov335_c3_cas_quota.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"C3 unit test failed:\n{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
