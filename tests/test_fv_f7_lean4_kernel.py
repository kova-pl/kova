import tempfile
import unittest
from pathlib import Path

from tools.fv_verify.lean4_replay_checker import replay_lean4_file

EXPECTED_THEOREMS = [
    "KovarVerif.hir_ref_subtype_exact",
    "KovarVerif.no_privilege_escalation_to_mut",
    "KovarVerif.hir_adapt_ref_owned_stays_none",
    "KovarVerif.push_island_preserves_valid_forest",
    "KovarVerif.ownership_join_sound",
    "KovarVerif.core_if_wp_sound",
    "KovarVerif.core_assign_wp_sound",
]


class TestFvF7Lean4Kernel(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]
        self.lean_file = self.repo_root / "tools/fv_verify/lean4/KovarVerif.lean"

    def test_real_lean4_kernel_checks_all_7_theorems_with_clean_axioms(self) -> None:
        res = replay_lean4_file(self.lean_file, EXPECTED_THEOREMS)
        self.assertTrue(res["accepted"], f"Lean 4 replay failed: {res}")
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertIn("4.14.0", res["lean_version"])
        for thm in EXPECTED_THEOREMS:
            self.assertIn(thm, res["axioms_by_theorem"])

    def test_lean4_auditor_rejects_sorry_and_custom_axiom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_sorry = Path(tmp) / "BadSorry.lean"
            bad_sorry.write_text("theorem t : False := by sorry\n#print axioms t\n", encoding="utf-8")
            r1 = replay_lean4_file(bad_sorry, ["t"])
            self.assertFalse(r1["accepted"])
            self.assertTrue(any("sorryAx" in r for r in r1["reasons"]))

            bad_ax = Path(tmp) / "BadAx.lean"
            bad_ax.write_text("axiom cheat : False\ntheorem t : False := cheat\n#print axioms t\n", encoding="utf-8")
            r2 = replay_lean4_file(bad_ax, ["t"])
            self.assertFalse(r2["accepted"])
            self.assertTrue(any("unauthorized_axiom:t:cheat" in r for r in r2["reasons"]))


if __name__ == "__main__":
    unittest.main()
