import unittest

from research.trv_formal_verif.r9_forest_pilot.forest_pilot import (
    check_outlives_against_oracle,
    prove_push_island_preserves_valid_forest_z3,
    run_forest_pilot,
)


class TestTrvR9ForestPilot(unittest.TestCase):
    def test_constructor_closed_loop_z3_proof(self) -> None:
        res = prove_push_island_preserves_valid_forest_z3()
        self.assertEqual(res["verdict"], "proved")
        self.assertEqual(res["verification_level"], "smt_verdict")

    def test_forest_pilot_positives_negatives_and_boundaries(self) -> None:
        rep = run_forest_pilot()
        self.assertEqual(rep["positive_bounded_cross_check"]["verdict"], "proved")
        self.assertEqual(rep["positive_bounded_cross_check"]["verification_level"], "bounded_oracle")
        for k, v in rep["in_contract_mutants"].items():
            self.assertEqual(v, "refuted", f"mutant {k} not refuted")
        self.assertTrue(rep["constructor_boundary_rejections"]["cyclic_forest_rejected"])
        self.assertTrue(rep["constructor_boundary_rejections"]["oob_parent_rejected"])

    def test_reversed_direction_counterexample_satisfies_valid_forest(self) -> None:
        ce = check_outlives_against_oracle("reversed_direction", max_n=3)
        self.assertEqual(ce["verdict"], "refuted")
        self.assertTrue(ce["requires_satisfied"])


if __name__ == "__main__":
    unittest.main()
