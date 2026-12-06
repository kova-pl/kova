#!/usr/bin/env python3
"""Independent Proof & Counterexample Checker + Content-Addressed Receipt Store (TRV-R6 / KOV-848)."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from research.trv_formal_verif.r1_semantics.semantics import (
    FrozenTheorem,
    VerificationLevel,
    Verdict,
)
from research.trv_formal_verif.r2_corpus.independent_oracle import verify_counterexample_in_contract


@dataclass(frozen=True)
class LemmaNode:
    lemma_id: str
    has_sorry: bool = False
    axioms_used: tuple[str, ...] = ()
    deps: tuple[str, ...] = ()


@dataclass(frozen=True)
class DependencyRef:
    dep_id: str
    dep_digest: str
    dep_scope: str


@dataclass(frozen=True)
class ProofCandidate:
    theorem_id: str
    frozen_digest: str
    transitive_defs: dict[str, str]
    source_sha256: str
    ir_digest: str
    contract_digest: str
    semantic_profile: str
    target_scope: str
    required_obligations: tuple[str, ...]
    discharged_obligations: tuple[str, ...]
    lemmas: dict[str, LemmaNode]
    root_lemma_id: str
    claimed_level: VerificationLevel
    claimed_verdict: Verdict
    precondition_feasible: bool = True
    uses_native_eval: bool = False
    dependencies: tuple[DependencyRef, ...] = ()
    counterexample: dict[str, Any] | None = None
    requires_spec: dict[str, Any] | None = None


@dataclass(frozen=True)
class CheckDecision:
    accepted: bool
    reasons: tuple[str, ...]
    effective_level: VerificationLevel
    receipt_digest: str | None = None


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_receipt_digest(cand: ProofCandidate) -> str:
    return _canonical_hash(
        {
            "theorem_id": cand.theorem_id,
            "frozen_digest": cand.frozen_digest,
            "source_sha256": cand.source_sha256,
            "ir_digest": cand.ir_digest,
            "contract_digest": cand.contract_digest,
            "semantic_profile": cand.semantic_profile,
            "target_scope": cand.target_scope,
            "discharged_obligations": sorted(cand.discharged_obligations),
            "claimed_level": cand.claimed_level.value,
            "claimed_verdict": cand.claimed_verdict.value,
        }
    )


class IndependentProofChecker:
    """Rejects forged, incomplete, axiom-polluted, stale, cyclic, or cross-scope proof candidates."""

    def verify(
        self,
        cand: ProofCandidate,
        frozen: FrozenTheorem,
        active_dep_digests: dict[str, tuple[str, str]] | None = None,
        dep_graph: dict[str, list[str]] | None = None,
    ) -> CheckDecision:
        reasons: list[str] = []

        # 1. Theorem & transitive definition freeze check
        if cand.theorem_id != frozen.theorem_id:
            reasons.append("theorem_id_mismatch")
        if cand.frozen_digest != frozen.canonical_digest():
            reasons.append("frozen_theorem_digest_tampered")
        if cand.transitive_defs != frozen.transitive_defs:
            reasons.append("transitive_definitions_tampered")
        if cand.semantic_profile != frozen.semantic_profile:
            reasons.append("semantic_profile_mismatch")

        # 2. Precondition feasibility (reject vacuous proofs)
        if cand.claimed_verdict == Verdict.PROVED and not cand.precondition_feasible:
            reasons.append("vacuous_precondition_masquerading_as_proved")

        # 3. Native evaluation TCB policy
        if cand.uses_native_eval and cand.claimed_level == VerificationLevel.KERNEL_CHECKED:
            reasons.append("native_eval_disallowed_for_kernel_checked_label")

        # 4. Full obligation coverage (no missing VC)
        if cand.claimed_verdict == Verdict.PROVED:
            missing_vcs = sorted(set(cand.required_obligations) - set(cand.discharged_obligations))
            if missing_vcs:
                reasons.append(f"missing_vc_obligations:{missing_vcs}")

        # 5. Transitive sorry & axiom whitelist closure
        allowed = set(frozen.allowed_axioms)
        visited: set[str] = set()
        stack = [cand.root_lemma_id]
        while stack:
            lid = stack.pop()
            if lid in visited:
                continue
            visited.add(lid)
            node = cand.lemmas.get(lid)
            if node is None:
                reasons.append(f"missing_lemma_definition:{lid}")
                continue
            if node.has_sorry:
                reasons.append(f"sorry_detected_in:{lid}")
            for ax in node.axioms_used:
                if ax not in allowed:
                    reasons.append(f"unauthorized_axiom:{lid}:{ax}")
            stack.extend(node.deps)

        # 6. Dependency staleness, cross-scope, and cycle checks
        active = active_dep_digests or {}
        for dep in cand.dependencies:
            if dep.dep_id == cand.theorem_id:
                reasons.append(f"self_cyclic_dependency:{dep.dep_id}")
            if dep.dep_scope != cand.target_scope:
                reasons.append(f"cross_scope_dependency:{dep.dep_id}:{dep.dep_scope}!={cand.target_scope}")
            if dep.dep_id in active:
                expected_digest, expected_scope = active[dep.dep_id]
                if dep.dep_digest != expected_digest:
                    reasons.append(f"stale_dependency_digest:{dep.dep_id}")
                if dep.dep_scope != expected_scope:
                    reasons.append(f"dependency_scope_mismatch:{dep.dep_id}")

        if dep_graph and self._has_cycle(cand.theorem_id, dep_graph):
            reasons.append(f"cyclic_dependency_graph:{cand.theorem_id}")

        # 7. Counterexample validation when REFUTED
        if cand.claimed_verdict == Verdict.REFUTED:
            if cand.counterexample is None or cand.requires_spec is None:
                reasons.append("refuted_without_reproducible_counterexample")
            else:
                ce_ok, ce_reason = verify_counterexample_in_contract(
                    cand.requires_spec, cand.counterexample, cand.claimed_verdict.value
                )
                if not ce_ok:
                    reasons.append(f"invalid_counterexample:{ce_reason}")

        if reasons:
            return CheckDecision(
                accepted=False,
                reasons=tuple(reasons),
                effective_level=VerificationLevel.UNSUPPORTED,
                receipt_digest=None,
            )
        return CheckDecision(
            accepted=True,
            reasons=(),
            effective_level=cand.claimed_level,
            receipt_digest=compute_receipt_digest(cand),
        )

    @staticmethod
    def _has_cycle(start: str, graph: dict[str, list[str]]) -> bool:
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> bool:
            if node in visiting:
                return True
            if node in visited:
                return False
            visiting.add(node)
            for nxt in graph.get(node, ()):
                if dfs(nxt):
                    return True
            visiting.remove(node)
            visited.add(node)
            return False

        return dfs(start)


class ProofReceiptCAS:
    """Content-addressed receipt cache: never caches failures/unknowns, rejects forged entries, atomic publish."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._mem: dict[str, dict[str, Any]] = {}
        self._cache_dir = cache_dir

    @staticmethod
    def cache_key(cand: ProofCandidate) -> str:
        return _canonical_hash(
            {
                "theorem_id": cand.theorem_id,
                "frozen_digest": cand.frozen_digest,
                "source_sha256": cand.source_sha256,
                "ir_digest": cand.ir_digest,
                "contract_digest": cand.contract_digest,
                "semantic_profile": cand.semantic_profile,
                "target_scope": cand.target_scope,
            }
        )

    def publish(self, cand: ProofCandidate, decision: CheckDecision) -> bool:
        """Atomically publish ONLY accepted PROVED receipts; never cache failures or unknowns."""
        if not decision.accepted or cand.claimed_verdict != Verdict.PROVED or decision.receipt_digest is None:
            return False
        key = self.cache_key(cand)
        entry = {
            "cache_key": key,
            "theorem_id": cand.theorem_id,
            "verdict": cand.claimed_verdict.value,
            "verification_level": decision.effective_level.value,
            "receipt_digest": decision.receipt_digest,
        }
        self._mem[key] = entry
        if self._cache_dir is not None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._cache_dir / f"{key}.json"
            fd, tmp_name = tempfile.mkstemp(dir=str(self._cache_dir), prefix=".tmp_receipt_")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True, indent=2) + "\n")
                os.replace(tmp_name, target)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        return True

    def lookup(self, cand: ProofCandidate) -> tuple[bool, dict[str, Any] | None, str]:
        """Verify receipt digest on read so forged cache entries are never accepted."""
        key = self.cache_key(cand)
        entry = self._mem.get(key)
        if entry is None and self._cache_dir is not None:
            path = self._cache_dir / f"{key}.json"
            if path.is_file():
                entry = json.loads(path.read_text(encoding="utf-8"))
        if entry is None:
            return False, None, "cache_miss"
        expected = compute_receipt_digest(cand)
        if entry.get("receipt_digest") != expected:
            return False, None, "forged_cache_receipt_digest_mismatch"
        return True, entry, "cache_hit"
