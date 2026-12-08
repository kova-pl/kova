import unittest
from pathlib import Path

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2


class TestFvF5ExtractorV2(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_s0_scalar_functions_extracted_cleanly(self) -> None:
        for fn in ("hir_ref_subtype", "hir_adapt_ref", "hir_isolate_downgrades", "hir_modal_type_can_cross"):
            u = extract_stage1_unit_v2(self.repo_root, "compiler/hir_modal.keel", fn)
            self.assertTrue(u.coverage_complete, f"{fn} unmodeled: {u.unmodeled_constructs}")
            self.assertEqual(u.profile, "S0_SCALAR_ENUM")

    def test_s1_loop_and_index_hir_modal_outlives_extracted(self) -> None:
        u = extract_stage1_unit_v2(self.repo_root, "compiler/hir_modal.keel", "hir_modal_outlives")
        self.assertTrue(u.coverage_complete, f"unmodeled: {u.unmodeled_constructs}")
        self.assertEqual(u.profile, "S1_SEQ_LOOP")
        self.assertIn("loop_init", u.vc_obligations)
        self.assertIn("loop_decreases", u.vc_obligations)

    def test_s2_cleanup_loop_hir_cfg_unwind_tracks_external_call_dep(self) -> None:
        u = extract_stage1_unit_v2(self.repo_root, "compiler/hir_cfg.keel", "hir_cfg_unwind")
        self.assertTrue(u.coverage_complete, f"unmodeled: {u.unmodeled_constructs}")
        self.assertEqual(u.profile, "S2_LOCAL_STATE_CLEANUP")
        self.assertIn("hir_cfg_body_summary", u.external_call_deps)
        self.assertIn("cleanup_trace_lifo_and_errdefer_filter", u.vc_obligations)

    def test_unmodeled_recursive_ivec_mutation_remains_unsupported(self) -> None:
        u = extract_stage1_unit_v2(self.repo_root, "compiler/hir_modal.keel", "hir_modal_type_facts")
        self.assertFalse(u.coverage_complete)
        self.assertEqual(u.profile, "UNSUPPORTED")


if __name__ == "__main__":
    unittest.main()
