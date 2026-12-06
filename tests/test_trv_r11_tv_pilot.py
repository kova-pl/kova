import unittest

from research.trv_formal_verif.r11_tv_pilot.tv_pilot import (
    run_tv_pilot,
    verify_hoist_zero_trip_loop_poison,
)


class TestTrvR11TvPilot(unittest.TestCase):
    def test_tv_pilot_refinement_and_fact_boundaries(self) -> None:
        rep = run_tv_pilot()
        self.assertFalse(rep["alive2_available"])
        self.assertTrue(rep["positive"]["fact_consumer_match"])
        self.assertEqual(rep["positive"]["guarded_add_nsw_bv64"], "proved")
        self.assertEqual(rep["positive"]["guarded_hoist_zero_trip"], "proved")

        self.assertEqual(rep["negative"]["bad_nsw_overflow"], "refuted")
        self.assertEqual(rep["negative"]["missing_precondition"], "refuted")
        self.assertEqual(rep["negative"]["zero_trip_loop_poison"], "refuted")
        self.assertTrue(rep["negative"]["ownership_fact_rejected_for_numeric_pass"][0])
        self.assertTrue(rep["negative"]["stale_fact_digest_rejected"][0])

    def test_zero_trip_poison_counterexample_has_trip_count_zero(self) -> None:
        res = verify_hoist_zero_trip_loop_poison(True)
        self.assertEqual(res["verdict"], "refuted")
        self.assertEqual(res["counterexample"]["trip_count"], 0)


if __name__ == "__main__":
    unittest.main()
