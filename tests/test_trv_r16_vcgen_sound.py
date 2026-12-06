import unittest

from research.trv_formal_verif.r16_vcgen_sound.vcgen_sound import run_r16_bridge_study


class TestTrvR16VcgenSound(unittest.TestCase):
    def test_mechanized_vcgen_soundness_and_negative_mutants(self) -> None:
        rep = run_r16_bridge_study()
        self.assertEqual(rep["mechanized_rule_proofs"]["if_rule_sound"]["verdict"], "proved")
        self.assertEqual(rep["mechanized_rule_proofs"]["assign_rule_sound"]["verdict"], "proved")
        # Dropping else-branch VC must be refuted!
        self.assertEqual(rep["mechanized_rule_proofs"]["if_rule_missing_else_mutant"]["verdict"], "refuted")
        self.assertTrue(rep["common_mode_bug_demo"]["caught_by_independent_oracle"])
        self.assertEqual(rep["adr_decision"], "Adopt")


if __name__ == "__main__":
    unittest.main()
