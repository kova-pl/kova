"""Run verification fixtures beside their package-private Stage-1 dependencies."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.fv_verify.compiler import find_keelc


class TestVerificationConformance(unittest.TestCase):
    def test_stage1_verification_fixtures(self) -> None:
        root = Path(__file__).resolve().parents[1]
        compiler = find_keelc(root)
        directory = root / "tests" / "stage1_conformance"
        fixtures = sorted(
            fixture
            for prefix in ("fv_", "fv3_", "cpa_", "abi_verif_", "rt_verif_")
            for fixture in directory.glob(f"{prefix}*_test.keel")
        )
        self.assertTrue(fixtures, "No verification conformance fixtures found")
        fixtures.append(root / "tests" / "fv_kova_corpus" / "verified_algorithms.kova")
        with tempfile.TemporaryDirectory(prefix="keel-fv-") as scratch:
            source_dir = Path(scratch)
            for module in (root / "compiler").glob("*.keel"):
                shutil.copy2(module, source_dir / module.name)
            for fixture in fixtures:
                with self.subTest(fixture=fixture.name):
                    source = source_dir / fixture.name
                    shutil.copy2(fixture, source)
                    try:
                        result = subprocess.run(
                            [str(compiler), "test", str(source)],
                            cwd=source_dir,
                            env={**os.environ, "KEEL_STD_DIR": str(root / "std")},
                            capture_output=True, text=True, timeout=120,
                        )
                        transcript = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 0, transcript)
                        expected = re.findall(
                            r'^@test\("([^"]+)"\)', source.read_text(encoding="utf-8"), re.MULTILINE,
                        )
                        self.assertTrue(expected, f"{fixture.name} has no tests")
                        passed = re.findall(r"^\[PASS\] (.+)$", transcript, re.MULTILINE)
                        self.assertCountEqual(passed, expected, transcript)
                    finally:
                        source.unlink()
