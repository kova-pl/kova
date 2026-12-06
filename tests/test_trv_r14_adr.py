import json
import unittest
from pathlib import Path

from research.trv_formal_verif.r14_adr.replay_and_adr import run_independent_replay_and_adr


class TestTrvR14Adr(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]

    def test_clean_replay_and_four_state_adr(self) -> None:
        adr = run_independent_replay_and_adr(self.repo_root)
        self.assertTrue(adr["hard_gates_passed"])
        self.assertTrue(adr["ordinary_build_zero_external_solver"])
        decisions = {c["capability"]: c["decision"] for c in adr["capability_adrs"]}
        self.assertEqual(decisions["independent_proof_checker_and_atomic_cas"], "Adopt")
        self.assertEqual(decisions["lean4_scaffold_and_llm_agent_routing"], "Inconclusive")
        self.assertEqual(decisions["stackless_coroutine_global_concurrency_proof"], "Unsupported")

        saved = self.repo_root / "research/trv_formal_verif/r14_adr/adr_summary.json"
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(data["issue"], "KOV-856")


if __name__ == "__main__":
    unittest.main()
