import unittest
from pathlib import Path

from research.trv_formal_verif.r8_scalar_pilot.scalar_pilot import (
    check_i64_boundary_z3,
    prove_no_privilege_escalation_z3,
    run_scalar_pilot,
)


class TestTrvR8ScalarPilot(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_full_scalar_pilot_positives_and_negatives(self) -> None:
        rep = run_scalar_pilot(self.repo_root)
        for k, v in rep["positive"].items():
            self.assertEqual(v, "proved", f"positive {k} failed")
        for k, v in rep["negative"].items():
            self.assertEqual(v, "refuted", f"negative {k} not refuted")
        self.assertEqual(rep["verification_level"], "smt_verdict")

    def test_off_by_one_counterexample_triggers_real_trap(self) -> None:
        obo = check_i64_boundary_z3(off_by_one_bug=True)
        self.assertEqual(obo["verdict"], "refuted")
        self.assertEqual(obo["independent_exit"], "trap")

    def test_no_privilege_escalation_corollary(self) -> None:
        esc = prove_no_privilege_escalation_z3(self.repo_root)
        self.assertEqual(esc["verdict"], "proved")


if __name__ == "__main__":
    unittest.main()
