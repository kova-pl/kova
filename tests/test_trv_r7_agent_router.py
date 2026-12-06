import unittest
from dataclasses import replace

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r6_checker.attack_suite import _baseline_valid_candidate
from research.trv_formal_verif.r6_checker.proof_checker import ProofReceiptCAS
from research.trv_formal_verif.r7_agent_router.router import (
    AgentProposal,
    BudgetLimits,
    CancellationToken,
    TieredVerificationRouter,
)


class TestTrvR7AgentRouter(unittest.TestCase):
    def test_deterministic_first_and_zero_llm_warm_replay(self) -> None:
        cas = ProofReceiptCAS()
        router = TieredVerificationRouter(cas)
        frozen, valid = _baseline_valid_candidate()

        # Cold run: deterministic solver succeeds, 0 LLM tokens
        r_cold = router.route(
            case_id="C1",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=lambda: (Verdict.PROVED, valid),
        )
        self.assertEqual(r_cold.route_taken, "deterministic_proved")
        self.assertEqual(r_cold.verdict, Verdict.PROVED)
        self.assertEqual(r_cold.llm_tokens_used, 0)
        self.assertFalse(r_cold.cache_hit)

        # Warm replay: hits CAS without invoking solver or LLM
        def fail_if_called():
            raise AssertionError("deterministic solver should not run on warm cache hit")

        r_warm = router.route(
            case_id="C1",
            worktree_id="wt-b",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=fail_if_called,
        )
        self.assertEqual(r_warm.route_taken, "cache_replay")
        self.assertTrue(r_warm.cache_hit)
        self.assertEqual(r_warm.llm_tokens_used, 0)

    def test_unsupported_never_routed_to_agent(self) -> None:
        router = TieredVerificationRouter(ProofReceiptCAS())
        frozen, valid = _baseline_valid_candidate()
        called = {"agent": False}

        def bad_agent(api, attempt):
            called["agent"] = True
            return AgentProposal(valid, tokens_spent=100)

        res = router.route(
            case_id="C-UNSUP",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=False,
            deterministic_solver=lambda: (Verdict.UNKNOWN, None),
            agent_proposer=bad_agent,
        )
        self.assertEqual(res.verdict, Verdict.UNSUPPORTED)
        self.assertEqual(res.route_taken, "unsupported_early_exit")
        self.assertFalse(called["agent"])

    def test_refuted_stops_immediately_without_agent_proof_search(self) -> None:
        router = TieredVerificationRouter(ProofReceiptCAS())
        frozen, valid = _baseline_valid_candidate()
        refuted_cand = replace(
            valid,
            claimed_verdict=Verdict.REFUTED,
            counterexample={"actual": 3, "expected": 1},
            requires_spec={"kind": "ref_pair"},
        )
        called = {"agent": False}
        res = router.route(
            case_id="C-REFUTED",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=lambda: (Verdict.REFUTED, refuted_cand),
            agent_proposer=lambda api, att: (called.__setitem__("agent", True) or AgentProposal(valid, 10)),
        )
        self.assertEqual(res.verdict, Verdict.REFUTED)
        self.assertEqual(res.route_taken, "deterministic_refuted")
        self.assertFalse(called["agent"])

    def test_agent_cannot_cheat_and_budget_or_cancel_never_publishes_success(self) -> None:
        cas = ProofReceiptCAS()
        router = TieredVerificationRouter(cas)
        frozen, valid = _baseline_valid_candidate()

        # 1. Agent tampers frozen_digest -> rejected across all retries
        cheater = replace(valid, frozen_digest="0" * 64)
        r_cheat = router.route(
            case_id="C-CHEAT",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=lambda: (Verdict.UNKNOWN, None),
            agent_proposer=lambda api, att: AgentProposal(cheater, tokens_spent=500),
            budget=BudgetLimits(max_tokens=5000, max_repairs=2),
        )
        self.assertEqual(r_cheat.verdict, Verdict.UNKNOWN)
        self.assertIn("frozen_theorem_digest_tampered", r_cheat.checker_reasons)

        # 2. Budget exhaustion -> TIMEOUT, not PROVED
        r_budget = router.route(
            case_id="C-BUDGET",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=lambda: (Verdict.UNKNOWN, None),
            agent_proposer=lambda api, att: AgentProposal(valid, tokens_spent=99999),
            budget=BudgetLimits(max_tokens=1000, max_repairs=3),
        )
        self.assertEqual(r_budget.verdict, Verdict.TIMEOUT)

        # 3. Cancellation -> ERROR, never publishes
        ct = CancellationToken()
        ct.cancel()
        r_cancel = router.route(
            case_id="C-CANCEL",
            worktree_id="wt-a",
            frozen=frozen,
            base_candidate=valid,
            coverage_complete=True,
            deterministic_solver=lambda: (Verdict.PROVED, valid),
            cancel_token=ct,
        )
        self.assertEqual(r_cancel.route_taken, "cancelled")
        self.assertEqual(r_cancel.verdict, Verdict.ERROR)


if __name__ == "__main__":
    unittest.main()
