#!/usr/bin/env python3
"""C1 (KOV-928): Pure-Kovar Zero-C/C++ Gate + `--sanitize=mem` Verification Suite."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests.stage_smoke_sources import stage_smoke_std


REPO_ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestC1RegionContract(unittest.TestCase):
    def test_zero_c_cpp_purity(self) -> None:
        cov_dir = REPO_ROOT / "compiler" / "coverage"
        test_dir = REPO_ROOT / "tests" / "coverage"
        forbidden = [
            p
            for root in (cov_dir, test_dir)
            for p in root.rglob("*")
            if p.suffix in {".c", ".h", ".cpp", ".hpp", ".cc"}
        ]
        self.assertEqual(forbidden, [], f"Forbidden C/C++ files found: {forbidden}")

    def test_kova_sanitize_mem_suite(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            std_dir = stage_smoke_std(Path(tmp) / "stage0")
            pkg_dir = Path(tmp) / "coverage"
            pkg_dir.mkdir()
            shutil.copytree(REPO_ROOT / "compiler" / "storage", pkg_dir / "stage1" / "storage")
            shutil.copy2(REPO_ROOT / "compiler" / "coverage" / "region_contract.kova", pkg_dir / "region_contract.kova")
            test_source = (REPO_ROOT / "tests" / "coverage" / "test_c1_region_contract.kova").read_text(encoding="utf-8")
            test_source = test_source.replace("import std.collections.{Vec}", "import stage1.storage.vec.{DomainVec}")
            test_source = test_source.replace("Vec[", "DomainVec[")
            (pkg_dir / "test_c1_region_contract.kova").write_text(test_source, encoding="utf-8")

            env = os.environ.copy()
            env["TMPDIR"] = str(EXEC_TMP_ROOT)
            env["KOVA_STD_DIR"] = str(std_dir)
            res = subprocess.run(
                [str(KOVA_BIN), "test", "--sanitize=mem", str(pkg_dir / "test_c1_region_contract.kova")],
                cwd=pkg_dir,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"kova test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
