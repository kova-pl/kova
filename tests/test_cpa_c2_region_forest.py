import unittest
from pathlib import Path

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestCpaC2RegionForest(unittest.TestCase):
    def test_lean4_forest_closure_and_outlives_extraction(self) -> None:
        root = Path(__file__).resolve().parents[1]
        unit = extract_stage1_unit_v2(root, "compiler/hir_modal.keel", "hir_modal_outlives")
        self.assertTrue(unit.coverage_complete)
        self.assertEqual(unit.profile, "S1_SEQ_LOOP")

        lean_file = root / "tools/fv_verify/lean4/KovarCpaForest.lean"
        theorems = [
            "KovarCpaForest.cpa_c2_empty_forest_valid",
            "KovarCpaForest.cpa_c2_push_root_preserves_valid",
            "KovarCpaForest.cpa_c2_push_child_preserves_valid",
            "KovarCpaForest.cpa_c2_step_strictly_decreases_nat_rank",
            "KovarCpaForest.cpa_c2_outlives_reflexive_on_valid_region",
            "KovarCpaForest.cpa_c2_init_push_query_end_to_end_closed",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")


if __name__ == "__main__":
    unittest.main()
