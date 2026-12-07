#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1159 (MVS-E01 Cross-Language Task Benchmark)."""

from __future__ import annotations

import unittest

from research.mvs_e01_task_benchmark.run_e01_task_benchmark_experiment import (
    MODULE_DIR,
    run_experiment,
)


class TestKov1159MvsE01TaskBenchmark(unittest.TestCase):
    def test_eight_category_benchmark_and_isolation(self) -> None:
        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1159")
        self.assertEqual(summary["total_tasks"], 8)
        expected_cats = ["HTTP", "LRU", "IR", "ECS", "AsyncServer", "PersistentDS", "UIState", "CRUD"]
        self.assertEqual(summary["coverage_categories"], expected_cats)
        self.assertTrue(summary["all_held_out_isolated"])
        self.assertEqual(summary["positive_reference_pass_rate"], 1.0)
        self.assertEqual(summary["negative_defect_rejection_rate"], 1.0)
        self.assertTrue((MODULE_DIR / "task_benchmark_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
