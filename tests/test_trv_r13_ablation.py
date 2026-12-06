import json
import unittest
from pathlib import Path

from research.trv_formal_verif.r13_ablation.ablation_runner import run_ablation_suite, wilson_ci_95


class TestTrvR13Ablation(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_ablation_deterministic_arms_and_honest_pending_llm_arms(self) -> None:
        rep = run_ablation_suite(self.repo_root)
        self.assertTrue(rep["attack_suite"]["zero_false_acceptance_gate"])
        self.assertEqual(rep["attack_suite"]["false_acceptances"], 0)
        self.assertTrue(rep["r15_r16_excluded_from_core_ablation"])
        self.assertTrue(rep["groups"]["A_deterministic_smt_and_oracle"]["executed"])
        self.assertEqual(
            rep["groups"]["A_deterministic_smt_and_oracle"]["core_checks_passed"],
            rep["groups"]["A_deterministic_smt_and_oracle"]["core_checks_total"],
        )
        # B/C paid LLM arms must NOT be fabricated
        self.assertFalse(rep["groups"]["B_agent_without_scaffold"]["executed"])
        self.assertEqual(rep["groups"]["C_agent_with_scaffold"]["verdict"], "Inconclusive")

    def test_wilson_ci_and_saved_report(self) -> None:
        lo, hi = wilson_ci_95(11, 11)
        self.assertGreater(lo, 0.7)
        self.assertLessEqual(hi, 1.0)
        saved = self.repo_root / "research/trv_formal_verif/r13_ablation/ablation_report.json"
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(data["issue"], "KOV-855")


if __name__ == "__main__":
    unittest.main()
