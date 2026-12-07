#!/usr/bin/env python3
"""Regression & oracle test suite for KOV-1127 (MVS-P01 Implicit Copy/Move/Alloc Audit)."""

from __future__ import annotations

import unittest

from research.mvs_p01_copy_alloc_audit.run_p01_copy_alloc_audit import (
    MODULE_DIR,
    run_experiment,
)


class TestKov1127MvsP01CopyAllocAudit(unittest.TestCase):
    def test_compiler_anchors_and_cost_ledger(self) -> None:
        summary = run_experiment()
        self.assertEqual(summary["issue_id"], "KOV-1127")
        self.assertTrue(summary["all_compiler_anchors_present"])
        self.assertEqual(summary["total_audited_operations"], 14)
        self.assertEqual(summary["non_locally_decidable_count"], 6)
        self.assertIn("OP02_STRING_CONCAT_HEAP_SCRATCH", summary["non_locally_decidable_op_ids"])
        self.assertIn("OP07_ENUM_MATCH_PAYLOAD_STACK_COPY", summary["non_locally_decidable_op_ids"])
        self.assertTrue((MODULE_DIR / "copy_alloc_audit_contract.kova").exists())


if __name__ == "__main__":
    unittest.main()
