import unittest

from research.trv_formal_verif.r12_coro_feasibility.coro_bmc import explore_coro_state_machine


class TestTrvR12CoroFeasibility(unittest.TestCase):
    def test_clean_state_machine_bounded_and_honest_scope(self) -> None:
        rep = explore_coro_state_machine("none", max_depth=8)
        self.assertEqual(rep["verdict"], "proved")
        self.assertEqual(rep["verification_level"], "bounded_oracle")
        self.assertEqual(rep["scope"], "bounded_domain")
        self.assertEqual(rep["adr_decision"], "Inconclusive")

    def test_all_three_concurrency_mutants_caught(self) -> None:
        for mutant, expected_violation in (
            ("lost_wakeup", "lost_wakeup_on_cancel"),
            ("duplicate_cleanup", "duplicate_cleanup"),
            ("cross_suspend_resource", "illegal_resource_across_suspend"),
        ):
            res = explore_coro_state_machine(mutant, max_depth=8)
            self.assertEqual(res["verdict"], "refuted")
            self.assertEqual(res["violation"], expected_violation)


if __name__ == "__main__":
    unittest.main()
