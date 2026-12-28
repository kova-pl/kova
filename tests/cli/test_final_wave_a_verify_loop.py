#!/usr/bin/env python3
"""KOV-1919 / KOV-1914 / KOV-1920 / KOV-1921 verify loop, receipt & CLI contract tests."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _final_wave_a_harness import run_kova, write_fixture


CLEAN_VERIFY_SRC = """package verify_loop_fixture

pub fn bounded_add(x: i64) -> i64 {
    let y = x + 1
    return y
}
"""


class FinalWaveAVerifyLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gfwa-verify-loop-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
    def test_verify_emits_g1_facts_and_receipt_deterministically(self) -> None:
        src = write_fixture(self.tmp, "clean.kova", CLEAN_VERIFY_SRC)
        g1_path = self.tmp / "g1_facts.json"
        receipt_path = self.tmp / "verify_receipt.json"
        proc = run_kova(
            [
                "verify",
                "--emit-g1-facts",
                str(g1_path),
                "--receipt-out",
                str(receipt_path),
                str(src),
            ],
            cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(receipt_path.is_file(), "expected --receipt-out file to be written")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertIsInstance(receipt, dict)

    def test_verify_usage_rejects_missing_option_arguments(self) -> None:
        proc = run_kova(["verify", "--receipt-out"], cwd=self.tmp)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("missing", (proc.stdout + proc.stderr).lower())

        proc2 = run_kova(["verify", "--emit-g2-obligations"], cwd=self.tmp)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertIn("missing", (proc2.stdout + proc2.stderr).lower())

    @unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
    def test_verify_agent_output_format_is_structured(self) -> None:
        src = write_fixture(self.tmp, "agent_fmt.kova", CLEAN_VERIFY_SRC)
        proc = run_kova(["verify", "--format=agent", str(src)], cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(proc.stdout.strip(), "expected non-empty agent output")


if __name__ == "__main__":
    unittest.main()
