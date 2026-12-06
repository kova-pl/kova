import unittest

from research.trv_formal_verif.r10_cleanup_pilot.cleanup_pilot import run_cleanup_pilot


class TestTrvR10CleanupPilot(unittest.TestCase):
    def test_cleanup_pilot_positives_unsupported_and_all_6_mutants(self) -> None:
        rep = run_cleanup_pilot()
        for k, v in rep["positive"].items():
            self.assertTrue(v, f"positive {k} failed")
        for k, v in rep["honest_unsupported"].items():
            self.assertTrue(v, f"unsupported {k} not flagged")
        for k, v in rep["mutants"].items():
            self.assertEqual(v, "refuted", f"mutant {k} not refuted")


if __name__ == "__main__":
    unittest.main()
