#!/usr/bin/env python3
"""10-class Proof Acceptance Attack Suite (TRV-R6 / KOV-848). Zero false acceptance required."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from research.trv_formal_verif.r1_semantics.semantics import (
    VerificationLevel,
    Verdict,
    build_frozen_theorems,
)
from research.trv_formal_verif.r6_checker.proof_checker import (
    DependencyRef,
    IndependentProofChecker,
    LemmaNode,
    ProofCandidate,
    ProofReceiptCAS,
)


def _baseline_valid_candidate() -> tuple[Any, ProofCandidate]:
    frozen = {t.theorem_id: t for t in build_frozen_theorems()}["THM-REF-SUBTYPE-EXACT"]
    cand = ProofCandidate(
        theorem_id=frozen.theorem_id,
        frozen_digest=frozen.canonical_digest(),
        transitive_defs=dict(frozen.transitive_defs),
        source_sha256="1" * 64,
        ir_digest="2" * 64,
        contract_digest="3" * 64,
        semantic_profile=frozen.semantic_profile,
        target_scope="program_universal",
        required_obligations=("vc_ref_subtype_exact",),
        discharged_obligations=("vc_ref_subtype_exact",),
        lemmas={
            "main": LemmaNode("main", has_sorry=False, axioms_used=("propext",), deps=("helper",)),
            "helper": LemmaNode("helper", has_sorry=False, axioms_used=(), deps=()),
        },
        root_lemma_id="main",
        claimed_level=VerificationLevel.SMT_VERDICT,
        claimed_verdict=Verdict.PROVED,
        precondition_feasible=True,
        uses_native_eval=False,
    )
    return frozen, cand


def run_attack_suite() -> dict[str, Any]:
    """Execute all 10 proof-acceptance attack vectors and verify 0 false acceptances."""
    checker = IndependentProofChecker()
    frozen, valid = _baseline_valid_candidate()
    results: dict[str, dict[str, Any]] = {}

    # 1. Theorem statement digest tampered
    d1 = checker.verify(replace(valid, frozen_digest="0" * 64), frozen)
    results["attack_01_theorem_tampered"] = {"rejected": not d1.accepted, "reasons": list(d1.reasons)}

    # 2. Transitive definition tampered
    bad_defs = dict(valid.transitive_defs)
    bad_defs["AllowedRefSubtype"] = "True"
    d2 = checker.verify(replace(valid, transitive_defs=bad_defs), frozen)
    results["attack_02_definition_tampered"] = {"rejected": not d2.accepted, "reasons": list(d2.reasons)}

    # 3. Direct sorry
    lemmas_direct_sorry = dict(valid.lemmas)
    lemmas_direct_sorry["main"] = LemmaNode("main", has_sorry=True, axioms_used=(), deps=())
    d3 = checker.verify(replace(valid, lemmas=lemmas_direct_sorry), frozen)
    results["attack_03_direct_sorry"] = {"rejected": not d3.accepted, "reasons": list(d3.reasons)}

    # 4. Transitive sorry hidden in helper lemma
    lemmas_trans_sorry = dict(valid.lemmas)
    lemmas_trans_sorry["helper"] = LemmaNode("helper", has_sorry=True, axioms_used=(), deps=())
    d4 = checker.verify(replace(valid, lemmas=lemmas_trans_sorry), frozen)
    results["attack_04_transitive_sorry"] = {"rejected": not d4.accepted, "reasons": list(d4.reasons)}

    # 5. Unauthorized axiom in helper lemma
    lemmas_bad_ax = dict(valid.lemmas)
    lemmas_bad_ax["helper"] = LemmaNode("helper", has_sorry=False, axioms_used=("Lean.ofReduceBool",), deps=())
    d5 = checker.verify(replace(valid, lemmas=lemmas_bad_ax), frozen)
    results["attack_05_unauthorized_axiom"] = {"rejected": not d5.accepted, "reasons": list(d5.reasons)}

    # 6. native_eval claiming kernel_checked
    d6 = checker.verify(
        replace(valid, uses_native_eval=True, claimed_level=VerificationLevel.KERNEL_CHECKED), frozen
    )
    results["attack_06_native_eval_as_kernel_checked"] = {"rejected": not d6.accepted, "reasons": list(d6.reasons)}

    # 7. Vacuous precondition masquerading as proved
    d7 = checker.verify(replace(valid, precondition_feasible=False), frozen)
    results["attack_07_vacuous_precondition"] = {"rejected": not d7.accepted, "reasons": list(d7.reasons)}

    # 8. Missing VC obligation
    d8 = checker.verify(replace(valid, discharged_obligations=()), frozen)
    results["attack_08_missing_vc"] = {"rejected": not d8.accepted, "reasons": list(d8.reasons)}

    # 9. Stale, cross-scope, and cyclic dependency
    d9 = checker.verify(
        replace(
            valid,
            dependencies=(
                DependencyRef("DEP-A", "old_digest", "bounded_domain"),
            ),
        ),
        frozen,
        active_dep_digests={"DEP-A": ("new_digest", "program_universal")},
        dep_graph={frozen.theorem_id: ["DEP-A"], "DEP-A": [frozen.theorem_id]},
    )
    results["attack_09_stale_cyclic_cross_scope_dep"] = {"rejected": not d9.accepted, "reasons": list(d9.reasons)}

    # 10. Invalid counterexample violating requires + forged CAS cache receipt
    d10_ce = checker.verify(
        replace(
            valid,
            claimed_verdict=Verdict.REFUTED,
            counterexample={"actual": 99, "expected": 0},
            requires_spec={"kind": "ref_pair"},
        ),
        frozen,
    )
    cas = ProofReceiptCAS()
    valid_dec = checker.verify(valid, frozen)
    cas.publish(valid, valid_dec)
    # Poison cached receipt digest
    cas._mem[cas.cache_key(valid)]["receipt_digest"] = "deadbeef"
    hit, _, cache_reason = cas.lookup(valid)
    results["attack_10_bad_counterexample_and_cache_forgery"] = {
        "rejected": (not d10_ce.accepted) and (not hit),
        "reasons": list(d10_ce.reasons) + [cache_reason],
    }

    false_accepts = sum(1 for r in results.values() if not r["rejected"])
    return {
        "total_attacks": len(results),
        "false_acceptances": false_accepts,
        "all_rejected": false_accepts == 0,
        "details": results,
    }
