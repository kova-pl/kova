#!/usr/bin/env python3
"""W3: CAS quota/GC model plus kova_dev filesystem GC integration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import kova_dev


class TestCasQuotaAndGcModel(unittest.TestCase):
    def test_pure_kovar_quota_and_gc_suite(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT, prefix="w3_quota_") as tmp:
            pkg = Path(tmp)
            for name in ("cas_gc_quota.keel", "cas_singleflight.keel"):
                shutil.copy2(REPO_ROOT / "compiler/dev_cache" / name, pkg / name)
            shutil.copy2(
                REPO_ROOT / "tests/dev_cache/test_cas_quota_and_gc.keel",
                pkg / "test_cas_quota_and_gc.keel",
            )
            result = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", "test_cas_quota_and_gc.keel"],
                cwd=pkg,
                env={**os.environ, "TMPDIR": str(EXEC_TMP_ROOT)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
            for name in (
                "w3_sliding_gc_evicts_oldest_unleased_and_preserves_active_worktree",
                "w3_sliding_gc_reports_active_lease_floor_when_budget_is_impossible",
                "w3_quota_audit_dedups_inode_links_and_reports_all_categories",
                "w3_crashed_lease_recovery_and_singleflight_roots",
            ):
                self.assertIn(f"[PASS] {name}", result.stdout)


if __name__ == "__main__":
    unittest.main()
