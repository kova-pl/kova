import subprocess
import unittest
from pathlib import Path

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v3
from tools.fv_verify.lean4_replay_checker import replay_lean4_file
from tools.fv_verify.local_tv_bv64 import verify_hir_to_llvm_rewrite_bv64


class TestCpaC9TypeFactsAndTv(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_s3_extracts_hir_modal_type_facts_and_field_facts_completely(self) -> None:
        u_tf = extract_stage1_unit_v3(self.repo_root, "stage1/hir_modal.keel", "hir_modal_type_facts")
        u_ff = extract_stage1_unit_v3(self.repo_root, "stage1/hir_modal.keel", "hir_modal_field_facts")
        self.assertTrue(u_tf.coverage_complete, f"unmodeled: {u_tf.unmodeled_constructs}")
        self.assertEqual(u_tf.profile, "S3_RECURSIVE_TYPE_GRAPH")
        self.assertIn("dfs_unvisited_measure_decreases", u_tf.vc_obligations)
        self.assertTrue(u_ff.coverage_complete, f"unmodeled: {u_ff.unmodeled_constructs}")
        self.assertEqual(u_ff.profile, "S3_RECURSIVE_TYPE_GRAPH")

        lean_file = self.repo_root / "tools/fv_verify/lean4/KovarModalTypeFacts.lean"
        theorems = [
            "KovarModalTypeFacts.cpa_c9_cycle_opaque_blocks_crossing",
            "KovarModalTypeFacts.cpa_c9_field_union_can_cross_sound",
            "KovarModalTypeFacts.cpa_c9_dfs_mark_strictly_decreases_unvisited",
            "KovarModalTypeFacts.cpa_c9_visiting_set_clear_restores",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")

    def test_local_bv64_translation_validation_sound_and_catches_miscompiles(self) -> None:
        for ok_id in (
            "checked_add_to_llvm_sadd_with_overflow",
            "wrapping_add_to_llvm_add_nuw_nsw_free",
            "range_proved_bounds_check_elision",
        ):
            r = verify_hir_to_llvm_rewrite_bv64(ok_id)
            self.assertTrue(r["refines"], msg=str(r))
            self.assertEqual(r["evidence_kind"], "kernel_checked")

        for bad_id in (
            "buggy_wrapping_add_to_llvm_add_nsw",
            "buggy_dropped_div_zero_trap",
            "buggy_unguarded_bounds_check_elision",
        ):
            r = verify_hir_to_llvm_rewrite_bv64(bad_id)
            self.assertFalse(r["refines"], msg=str(r))
            self.assertIn("counterexample_u64", r)

    def test_zero_c_cpp_files_across_entire_21_pr_stack(self) -> None:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "lane/fv-v04x-pure-kovar..HEAD"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            check=True,
        )
        cpp_exts = (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".inc")
        offenders = [f for f in proc.stdout.splitlines() if f.strip().endswith(cpp_exts)]
        self.assertEqual(offenders, [], f"Zero-C/C++ invariant violated: {offenders}")


if __name__ == "__main__":
    unittest.main()
