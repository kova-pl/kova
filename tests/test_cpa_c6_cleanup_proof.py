import unittest
from pathlib import Path

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestCpaC6CleanupProof(unittest.TestCase):
    def test_real_hir_cfg_unwind_and_lean4_proofs(self) -> None:
        root = Path(__file__).resolve().parents[1]
        u_unwind = extract_stage1_unit_v2(root, "compiler/hir_cfg.kova", "hir_cfg_unwind")
        u_leave = extract_stage1_unit_v2(root, "compiler/hir_cfg.kova", "hir_cfg_leave")
        self.assertTrue(u_unwind.coverage_complete, msg=str(u_unwind))
        self.assertEqual(u_unwind.profile, "S2_LOCAL_STATE_CLEANUP")
        self.assertIn("hir_cfg_leave", u_leave.symbol)

        lean_file = root / "tools/fv_verify/lean4/KovarCpaCleanup.lean"
        theorems = [
            "KovarCpaCleanup.cpa_c6_errdefer_skipped_on_normal_exit",
            "KovarCpaCleanup.cpa_c6_persistent_chain_sibling_isolation",
            "KovarCpaCleanup.cpa_c6_unwind_stops_at_floor",
            "KovarCpaCleanup.cpa_c6_diverging_cleanup_suppresses_original_exit",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
