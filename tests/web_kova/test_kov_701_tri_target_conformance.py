#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance tests for KOV-701 (Web C7) Native/Wasm/JS tri-target conformance & minimizer."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_tri_target_diff_harness import (  # noqa: E402
    reduce_to_minimal_kova_repro,
    run_full_tri_target_signoff,
)


class TestKov701TriTargetConformance(unittest.TestCase):
    def test_nine_domains_oracle_node_and_real_chromium_signoff(self) -> None:
        receipt = run_full_tri_target_signoff()
        self.assertGreaterEqual(receipt["corpus_numeric_cases"], 112)
        self.assertEqual(receipt["numeric_targets_compared_to_oracle"], ["native", "wasm32", "js-esm"])
        self.assertEqual(receipt["semantic_domains_verified"], 9)
        self.assertTrue(receipt["incremental_verified"])
        self.assertTrue(receipt["chromium_verified"])

        nr = receipt["node_res"]
        self.assertEqual(nr["numericMismatches"], [])
        self.assertEqual(nr["utf8Len"], 20)
        self.assertEqual(nr["utf8Sub"], "编程语言")
        self.assertEqual(nr["utf8Trap"], "invalid_utf8_char_boundary")
        self.assertTrue(nr["mvsIsolated"])
        self.assertEqual(nr["evalTrace"], ["L", "M", "R"])
        self.assertEqual(nr["lrSum"], "35")
        self.assertEqual((nr["okTag"], nr["errTag"]), ("Ok", "Err"))
        self.assertEqual(nr["cleanupLog"], ["second", "first"])
        self.assertTrue(nr["lateWriteBlocked"])
        self.assertEqual(nr["boxFinalCount"], 1)
        self.assertEqual(nr["staleHandleTrap"], "stale_or_disposed_handle")
        self.assertEqual(nr["grownViewTrap"], "borrowed_view_detached_by_memory_grow")
        self.assertTrue(nr["hybridVerified"])
        self.assertTrue(nr["negZeroDistinguished"])

    def test_delta_debugging_counterexample_minimizer(self) -> None:
        # Simulate a buggy JS lowering that loses precision above 2^53 (Number.MAX_SAFE_INTEGER)
        complex_program = [
            {"var": "a", "expr": "10 + 20", "subexpr_candidates": ["30"]},
            {"var": "b", "expr": "a * 2", "subexpr_candidates": ["60"]},
            {"var": "c", "expr": "100 - 50", "subexpr_candidates": ["50"]},
            {
                "var": "buggy",
                "expr": "(9007199254740993 + 0) + (1 - 1)",
                "subexpr_candidates": ["9007199254740993 + 0", "9007199254740993"],
            },
            {"var": "d", "expr": "42", "subexpr_candidates": []},
        ]

        def injected_bug_diverges(prog: list[dict]) -> bool:
            # Diverges whenever exact 64-bit literal 9007199254740993 is evaluated
            return any("9007199254740993" in st["expr"] for st in prog)

        minimized = reduce_to_minimal_kova_repro(complex_program, injected_bug_diverges)
        self.assertEqual(minimized["original_stmt_count"], 5)
        self.assertEqual(minimized["reduced_stmt_count"], 1)
        self.assertEqual(minimized["reduced_stmts"][0]["expr"], "9007199254740993 + 0")
        self.assertIn("let buggy = 9007199254740993 + 0;", minimized["minimal_kova_snippet"])

    def test_pure_kova_hygiene_and_zero_cxx_edits(self) -> None:
        kova_src = (REPO_ROOT / "compiler" / "web" / "tri_target_signoff.kova").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\+\+|\borelse\b|catch\s*\||::|\bgen\b", kova_src))
        diff_files = subprocess.check_output(["git", "diff", "--name-only", "origin/main"], cwd=REPO_ROOT, text=True).splitlines()
        for f in diff_files:
            self.assertIsNone(re.search(r"\.(c|cc|cpp|cxx|h|hpp|mm)$|CMakeLists\.txt$", f))


if __name__ == "__main__":
    unittest.main()
