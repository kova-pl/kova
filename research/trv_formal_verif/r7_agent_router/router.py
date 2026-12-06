#!/usr/bin/env python3
"""Tiered deterministic-first verification router with bounded Agent loop & CAS replay (TRV-R7 / KOV-849)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from research.trv_formal_verif.r1_semantics.semantics import (
    FrozenTheorem,
    VerificationLevel,
    Verdict,
)
from research.trv_formal_verif.r6_checker.proof_checker import (
    CheckDecision,
    IndependentProofChecker,
    ProofCandidate,
    ProofReceiptCAS,
)


@dataclass(frozen=True)
class BudgetLimits:
    max_tokens: int = 50000
    max_wall_sec: float = 900.0
    max_rss_mib: int = 2048
    max_repairs: int = 3


@dataclass
class CancellationToken:
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True


@dataclass(frozen=True)
class RouteCostRecord:
    case_id: str
    worktree_id: str
    route_taken: str  # "cache_replay" | "unsupported_early_exit" | "deterministic_proved" | "deterministic_refuted" | "agent_proved" | "agent_exhausted" | "cancelled"
    verdict: Verdict
    verification_level: VerificationLevel
    cache_hit: bool
    llm_tokens_used: int
    repair_attempts: int
    wall_ms: float
    checker_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentProposal:
    candidate: ProofCandidate
    tokens_spent: int
    wall_sec: float = 0.01


class BoundedAgentToolAPI:
    """Read-only frozen program/spec/lemma inspection + writable candidate-only submission."""

    def __init__(
        self,
        frozen: FrozenTheorem,
        goals: list[str],
        lemma_library: dict[str, str],
        checker: IndependentProofChecker,
    ) -> None:
        self._frozen = frozen
        self._goals = tuple(goals)
        self._lemmas = dict(lemma_library)
        self._checker = checker

    def list_goals(self) -> tuple[str, ...]:
        return self._goals

    def inspect_goal(self, goal_id: str) -> dict[str, Any]:
        return {
            "theorem_id": self._frozen.theorem_id,
            "frozen_digest": self._frozen.canonical_digest(),
            "goal_id": goal_id,
            "writable_holes": list(self._frozen.writable_proof_holes),
        }

    def search_lemmas(self, keyword: str) -> dict[str, str]:
        return {k: v for k, v in self._lemmas.items() if keyword.lower() in k.lower() or keyword.lower() in v.lower()}

    def check_replay(self, candidate: ProofCandidate) -> CheckDecision:
        return self._checker.verify(candidate, self._frozen)


class TieredVerificationRouter:
    """Deterministic-first router: CAS replay -> coverage gate -> deterministic solver -> bounded Agent."""

    def __init__(self, cas: ProofReceiptCAS, checker: IndependentProofChecker | None = None) -> None:
        self.cas = cas
        self.checker = checker or IndependentProofChecker()

    def route(
        self,
        case_id: str,
        worktree_id: str,
        frozen: FrozenTheorem,
        base_candidate: ProofCandidate,
        coverage_complete: bool,
        deterministic_solver: Callable[[], tuple[Verdict, ProofCandidate | None]],
        agent_proposer: Callable[[BoundedAgentToolAPI, int], AgentProposal] | None = None,
        budget: BudgetLimits | None = None,
        cancel_token: CancellationToken | None = None,
        lemma_library: dict[str, str] | None = None,
    ) -> RouteCostRecord:
        t0 = time.perf_counter()
        lim = budget or BudgetLimits()
        ct = cancel_token or CancellationToken()

        # 0. Cancellation before start
        if ct.cancelled:
            return RouteCostRecord(
                case_id=case_id,
                worktree_id=worktree_id,
                route_taken="cancelled",
                verdict=Verdict.ERROR,
                verification_level=VerificationLevel.UNSUPPORTED,
                cache_hit=False,
                llm_tokens_used=0,
                repair_attempts=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                checker_reasons=("cancelled_before_start",),
            )

        # 1. Warm CAS replay (requires zero LLM tokens, respects target_scope + digests)
        hit, entry, _ = self.cas.lookup(base_candidate)
        if hit and entry is not None:
            return RouteCostRecord(
                case_id=case_id,
                worktree_id=worktree_id,
                route_taken="cache_replay",
                verdict=Verdict(entry["verdict"]),
                verification_level=VerificationLevel(entry["verification_level"]),
                cache_hit=True,
                llm_tokens_used=0,
                repair_attempts=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 2. Coverage gate: semantic unsupported NEVER routed to Agent to guess implementation
        if not coverage_complete:
            return RouteCostRecord(
                case_id=case_id,
                worktree_id=worktree_id,
                route_taken="unsupported_early_exit",
                verdict=Verdict.UNSUPPORTED,
                verification_level=VerificationLevel.UNSUPPORTED,
                cache_hit=False,
                llm_tokens_used=0,
                repair_attempts=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                checker_reasons=("semantic_unsupported_not_routed_to_agent",),
            )

        # 3. Deterministic solver first
        det_verdict, det_cand = deterministic_solver()
        if det_verdict == Verdict.PROVED and det_cand is not None:
            dec = self.checker.verify(det_cand, frozen)
            if dec.accepted:
                self.cas.publish(det_cand, dec)
                return RouteCostRecord(
                    case_id=case_id,
                    worktree_id=worktree_id,
                    route_taken="deterministic_proved",
                    verdict=Verdict.PROVED,
                    verification_level=dec.effective_level,
                    cache_hit=False,
                    llm_tokens_used=0,
                    repair_attempts=0,
                    wall_ms=(time.perf_counter() - t0) * 1000.0,
                )

        if det_verdict == Verdict.REFUTED and det_cand is not None:
            dec = self.checker.verify(det_cand, frozen)
            # Verified counterexample goes to repair research; NEVER keep searching for a proof!
            return RouteCostRecord(
                case_id=case_id,
                worktree_id=worktree_id,
                route_taken="deterministic_refuted",
                verdict=Verdict.REFUTED if dec.accepted else Verdict.ERROR,
                verification_level=dec.effective_level,
                cache_hit=False,
                llm_tokens_used=0,
                repair_attempts=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
                checker_reasons=dec.reasons,
            )

        # 4. Backend UNKNOWN -> bounded Agent proof loop
        if det_verdict != Verdict.UNKNOWN or agent_proposer is None:
            return RouteCostRecord(
                case_id=case_id,
                worktree_id=worktree_id,
                route_taken="deterministic_unresolved",
                verdict=det_verdict,
                verification_level=VerificationLevel.UNSUPPORTED,
                cache_hit=False,
                llm_tokens_used=0,
                repair_attempts=0,
                wall_ms=(time.perf_counter() - t0) * 1000.0,
            )

        api = BoundedAgentToolAPI(
            frozen=frozen,
            goals=list(base_candidate.required_obligations),
            lemma_library=lemma_library or {},
            checker=self.checker,
        )
        tokens_total = 0
        wall_total = 0.0
        last_reasons: tuple[str, ...] = ()

        for attempt in range(1, lim.max_repairs + 1):
            if ct.cancelled:
                return RouteCostRecord(
                    case_id=case_id,
                    worktree_id=worktree_id,
                    route_taken="cancelled",
                    verdict=Verdict.ERROR,
                    verification_level=VerificationLevel.UNSUPPORTED,
                    cache_hit=False,
                    llm_tokens_used=tokens_total,
                    repair_attempts=attempt - 1,
                    wall_ms=(time.perf_counter() - t0) * 1000.0,
                    checker_reasons=("cancelled_during_agent_loop",),
                )
            proposal = agent_proposer(api, attempt)
            tokens_total += proposal.tokens_spent
            wall_total += proposal.wall_sec
            if tokens_total > lim.max_tokens or wall_total > lim.max_wall_sec:
                return RouteCostRecord(
                    case_id=case_id,
                    worktree_id=worktree_id,
                    route_taken="agent_exhausted",
                    verdict=Verdict.TIMEOUT,
                    verification_level=VerificationLevel.UNSUPPORTED,
                    cache_hit=False,
                    llm_tokens_used=tokens_total,
                    repair_attempts=attempt,
                    wall_ms=(time.perf_counter() - t0) * 1000.0,
                    checker_reasons=("budget_exhausted_never_publishes_success",),
                )
            dec = self.checker.verify(proposal.candidate, frozen)
            if dec.accepted and proposal.candidate.claimed_verdict == Verdict.PROVED:
                self.cas.publish(proposal.candidate, dec)
                return RouteCostRecord(
                    case_id=case_id,
                    worktree_id=worktree_id,
                    route_taken="agent_proved",
                    verdict=Verdict.PROVED,
                    verification_level=dec.effective_level,
                    cache_hit=False,
                    llm_tokens_used=tokens_total,
                    repair_attempts=attempt,
                    wall_ms=(time.perf_counter() - t0) * 1000.0,
                )
            last_reasons = dec.reasons

        return RouteCostRecord(
            case_id=case_id,
            worktree_id=worktree_id,
            route_taken="agent_exhausted",
            verdict=Verdict.UNKNOWN,
            verification_level=VerificationLevel.UNSUPPORTED,
            cache_hit=False,
            llm_tokens_used=tokens_total,
            repair_attempts=lim.max_repairs,
            wall_ms=(time.perf_counter() - t0) * 1000.0,
            checker_reasons=last_reasons,
        )
