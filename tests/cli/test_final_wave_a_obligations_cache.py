#!/usr/bin/env python3
"""KOV-1998 / KOV-2003 G2 obligations & resource-fact summary cache identity tests."""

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


ORDERED_RANGE_SRC = """package g2_ok_fixture

pub fn ordered_window() -> i64 {
    let mut sum: i64 = 0
    for i in 0..8 {
        sum += i
    }
    return sum
}
"""

ORDERED_RANGE_COMMENT_EDIT = """package g2_ok_fixture
// benign comment change must preserve semantic_ast_hash and cache_key

pub fn ordered_window() -> i64 {
    let mut sum: i64 = 0
    for i in 0..8 {
        sum += i
    }
    return sum
}
"""

INVERTED_RANGE_SRC = """package g2_bad_fixture

pub fn bad_window() -> i64 {
    let mut sum: i64 = 0
    for i in 12..4 {
        sum += i
    }
    return sum
}
"""


@unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
class FinalWaveAObligationsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gfwa-g2-cache-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_g2_obligations_proves_ordered_and_rejects_inverted_range(self) -> None:
        ok_src = write_fixture(self.tmp, "ok_range.kova", ORDERED_RANGE_SRC)
        ok_out = self.tmp / "ok_g2.json"
        proc_ok = run_kova(
            ["verify", "--emit-g2-obligations", str(ok_out), str(ok_src)],
            cwd=self.tmp,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        ok_items = json.loads(ok_out.read_text(encoding="utf-8"))
        self.assertTrue(any(item["status"] == "proven" and item["subject"] == "0..8" for item in ok_items), ok_items)

        bad_src = write_fixture(self.tmp, "bad_range.kova", INVERTED_RANGE_SRC)
        bad_out = self.tmp / "bad_g2.json"
        proc_bad = run_kova(
            ["verify", "--emit-g2-obligations", str(bad_out), str(bad_src)],
            cwd=self.tmp,
        )
        self.assertNotEqual(proc_bad.returncode, 0, "expected inverted range 12..4 to fail verify")
        bad_items = json.loads(bad_out.read_text(encoding="utf-8"))
        self.assertTrue(any(item["status"] == "violated" and item["subject"] == "12..4" for item in bad_items), bad_items)

    def test_resource_fact_cache_distinguishes_utf8_literals(self) -> None:
        summaries = []
        for literal in ("猫", "犬"):
            src = write_fixture(self.tmp, "cached_mod.kova", ORDERED_RANGE_SRC +
                                f'\npub fn label() -> String {{ return "{literal}" }}\n')
            out = self.tmp / "summary.json"
            proc = run_kova(["verify", "--fact-cache-dir", str(self.tmp / "cache"),
                             "--resource-summary-out", str(out), str(src)], cwd=self.tmp)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            summaries.append(json.loads(out.read_text(encoding="utf-8")))
        for field in ("semantic_ast_hash", "cache_key"):
            self.assertNotEqual(summaries[0][field], summaries[1][field])
        self.assertFalse(summaries[1]["cache_hit"])

    def test_resource_fact_summary_cache_hits_on_comment_only_edit_and_invalidates_on_range_edit(self) -> None:
        cache_dir = self.tmp / "fact_cache"
        src = write_fixture(self.tmp, "cached_mod.kova", ORDERED_RANGE_SRC)
        s1_path = self.tmp / "summary1.json"
        s2_path = self.tmp / "summary2.json"
        s3_path = self.tmp / "summary3.json"

        p1 = run_kova(
            [
                "verify",
                "--fact-cache-dir",
                str(cache_dir),
                "--resource-summary-out",
                str(s1_path),
                str(src),
            ],
            cwd=self.tmp,
        )
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        sum1 = json.loads(s1_path.read_text(encoding="utf-8"))
        self.assertEqual(sum1["schema"], "resource_fact_summary_v1")
        self.assertFalse(sum1["cache_hit"])

        src.write_text(ORDERED_RANGE_COMMENT_EDIT, encoding="utf-8", newline="\n")
        p2 = run_kova(
            [
                "verify",
                "--fact-cache-dir",
                str(cache_dir),
                "--resource-summary-out",
                str(s2_path),
                str(src),
            ],
            cwd=self.tmp,
        )
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        sum2 = json.loads(s2_path.read_text(encoding="utf-8"))
        self.assertEqual(sum2["cache_key"], sum1["cache_key"])
        self.assertTrue(sum2["cache_hit"])

        src.write_text(ORDERED_RANGE_SRC.replace("0..8", "0..16"), encoding="utf-8", newline="\n")
        p3 = run_kova(
            [
                "verify",
                "--fact-cache-dir",
                str(cache_dir),
                "--resource-summary-out",
                str(s3_path),
                str(src),
            ],
            cwd=self.tmp,
        )
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        sum3 = json.loads(s3_path.read_text(encoding="utf-8"))
        self.assertNotEqual(sum3["cache_key"], sum1["cache_key"])
        self.assertFalse(sum3["cache_hit"])


if __name__ == "__main__":
    unittest.main()
