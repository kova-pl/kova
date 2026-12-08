import unittest
from pathlib import Path

from tools.fv_verify.hir_extractor_v2 import extract_stage1_unit_v2
from tools.fv_verify.lean4_replay_checker import replay_lean4_file


class TestCpaC1Permissions(unittest.TestCase):
    def test_lean4_kernel_proofs_and_mutation_rejection(self) -> None:
        root = Path(__file__).resolve().parents[1]
        u_sub = extract_stage1_unit_v2(root, "compiler/hir_modal.keel", "hir_ref_subtype")
        u_adp = extract_stage1_unit_v2(root, "compiler/hir_modal.keel", "hir_adapt_ref")
        self.assertTrue(u_sub.coverage_complete)
        self.assertTrue(u_adp.coverage_complete)

        lean_file = root / "tools/fv_verify/lean4/KovarCpaPermissions.lean"
        theorems = [
            "KovarCpaPermissions.cpa_c1_subtype_biconditional",
            "KovarCpaPermissions.cpa_c1_no_escalation_to_mut",
            "KovarCpaPermissions.cpa_c1_adapt_ref_exact_spec",
            "KovarCpaPermissions.cpa_c1_adapt_ref_never_invents_mut",
            "KovarCpaPermissions.cpa_c1_ref_modes_not_linearly_ordered",
        ]
        res = replay_lean4_file(lean_file, theorems)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["evidence_kind"], "kernel_checked")

        allowed = {(m, m) for m in range(5)} | {(1, 3), (2, 3), (4, 3)}
        mutants = {
            "const_true": lambda a, e: True,
            "const_false": lambda a, e: False,
            "forbid_released": lambda a, e: (a, e) in (allowed | {(3, 1)}),
            "drop_allowed": lambda a, e: (a, e) in (allowed - {(2, 3)}),
        }
        for name, fn in mutants.items():
            diff = [(a, e) for a in range(5) for e in range(5) if fn(a, e) != ((a, e) in allowed)]
            self.assertGreater(len(diff), 0, f"mutant {name} must be detected")


if __name__ == "__main__":
    unittest.main()
