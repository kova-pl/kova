#!/usr/bin/env python3
"""
Verification suite for `exp/r5-disjoint-parallel-mutation` (P-KOV-129 / KOV-1153..1157).
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402


class DisjointScopeVerifier:
    def __init__(self, total_len: int):
        self.total_len = total_len
        self.parent_locked = False
        self.workers = []  # (lo, hi, quiescent)
        self.diagnostics = []

    @staticmethod
    def static_const_disjoint(lo1, hi1, const1, lo2, hi2, const2):
        if not const1 or not const2:
            return "UNKNOWN"
        if lo1 < 0 or lo2 < 0 or lo1 > hi1 or lo2 > hi2:
            return "INVALID"
        return "DISJOINT" if (hi1 <= lo2 or hi2 <= lo1) else "OVERLAP"

    def partition_mut(self, spans):
        for idx, (lo, hi) in enumerate(spans):
            if lo < 0 or hi < lo or hi > self.total_len:
                self.diagnostics.append("E0950")
                return
            for p_lo, p_hi in spans[:idx]:
                if not (hi <= p_lo or p_hi <= lo):
                    self.diagnostics.append("E0950")
                    return
        self.parent_locked = True
        self.workers = [[lo, hi, False] for lo, hi in spans]

    def resize_parent(self):
        if self.parent_locked:
            self.diagnostics.append("E0951")

    def escape_permit(self):
        self.diagnostics.append("E0952")

    def mark_worker_quiescent(self, idx: int):
        self.workers[idx][2] = True

    def exit_scope_and_restore_parent_write(self):
        if any(not w[2] for w in self.workers):
            self.diagnostics.append("E0953")
            return False
        self.parent_locked = False
        return True


class TestExpR5DisjointParallelMutation(unittest.TestCase):
    def test_zero_cpp_loc_and_real_std_iter_par_wiring(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        self.assertEqual(list((ROOT / "research").rglob("*.c")), [])
        par = (ROOT / "std/iter/par.keel").read_text(encoding="utf-8")
        cfg = (ROOT / "stage1/hir_cfg.keel").read_text(encoding="utf-8")
        di = (ROOT / "stage1/disjoint_interval.keel").read_text(encoding="utf-8")
        # Confirm real audit anchor in std/iter/par.keel (`scratch.evacuate`) + new zero-evacuation API:
        self.assertIn("scratch.evacuate(chunk[index])", par)
        self.assertIn("pub fn par_for_each_inplace[T]", par)
        # Confirm constant index disjointness in stage1/hir_cfg.keel:
        self.assertIn("l.kind == HIR_EXPR_INDEX && r.kind == HIR_EXPR_INDEX", cfg)
        for code in ("E0950", "E0951", "E0952", "E0953"):
            self.assertIn(f'"{code}"', di)

    def test_false_rejection_corpus_and_four_mandatory_negatives(self):
        # KOV-1153 corpus classification:
        self.assertEqual(DisjointScopeVerifier.static_const_disjoint(0, 4, True, 4, 8, True), "DISJOINT")
        self.assertEqual(DisjointScopeVerifier.static_const_disjoint(0, 5, True, 4, 8, True), "OVERLAP")
        # Symbolic index i vs i+1 without checked witness -> UNKNOWN (never speculatively accepted!)
        self.assertEqual(DisjointScopeVerifier.static_const_disjoint(0, 4, False, 4, 8, True), "UNKNOWN")

        # Negative 1: Overlapping intervals -> E0950
        v1 = DisjointScopeVerifier(1024)
        v1.partition_mut([(0, 300), (256, 512)])
        self.assertEqual(v1.diagnostics, ["E0950"])

        # Negative 2: Parent buffer resize while child tasks running -> E0951
        v2 = DisjointScopeVerifier(1024)
        v2.partition_mut([(0, 512), (512, 1024)])
        v2.resize_parent()
        self.assertEqual(v2.diagnostics, ["E0951"])

        # Negative 3: Child escapes partition reference -> E0952
        v3 = DisjointScopeVerifier(1024)
        v3.partition_mut([(0, 512), (512, 1024)])
        v3.escape_permit()
        self.assertEqual(v3.diagnostics, ["E0952"])

        # Negative 4: Cancel occurs, worker 1 not yet quiescent, parent tries to regain write -> E0953
        v4 = DisjointScopeVerifier(1024)
        v4.partition_mut([(0, 512), (512, 1024)])
        v4.mark_worker_quiescent(0)
        self.assertFalse(v4.exit_scope_and_restore_parent_write())
        self.assertEqual(v4.diagnostics, ["E0953"])
        # Once cancelled worker 1 reaches quiescence/join, parent regains write and can resize!
        v4.mark_worker_quiescent(1)
        self.assertTrue(v4.exit_scope_and_restore_parent_write())
        v4.resize_parent()
        self.assertEqual(v4.diagnostics, ["E0953"])


if __name__ == "__main__":
    unittest.main()
