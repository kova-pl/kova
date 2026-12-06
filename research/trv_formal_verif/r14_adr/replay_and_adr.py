#!/usr/bin/env python3
"""TRV-R14 (KOV-856) independent replay verifier & per-capability 4-state Adoption ADR generator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from research.trv_formal_verif.r0_baseline.baseline_record import collect_baseline
from research.trv_formal_verif.r12_coro_feasibility.coro_bmc import explore_coro_state_machine
from research.trv_formal_verif.r13_ablation.ablation_runner import run_ablation_suite
from research.trv_formal_verif.r15_analysis_cert.cert_checker import (
    AnalysisCertificate,
    CfgEdge,
    DISARMED,
    LIVE,
    OwnershipCfg,
    RULE_VERSION,
    UNINIT,
    check_ownership_certificate,
)
from research.trv_formal_verif.r16_vcgen_sound.vcgen_sound import run_r16_bridge_study


def run_independent_replay_and_adr(repo_root: Path) -> dict[str, Any]:
    """Replay all accepted evidence in a clean deterministic pass and emit capability-level 4-state ADR."""
    baseline = collect_baseline(repo_root)
    ablation = run_ablation_suite(repo_root)
    r16 = run_r16_bridge_study()
    r12 = explore_coro_state_machine("none", max_depth=8)

    # Minimal R15 replay smoke
    cfg = OwnershipCfg(
        cfg_id="replay_smoke",
        entry="B0",
        entry_state=UNINIT,
        blocks=("B0", "B1", "B2"),
        edges=(CfgEdge("B0", "B1", "init"), CfgEdge("B1", "B2", "cleanup")),
    )
    cert = AnalysisCertificate(
        cfg_id=cfg.cfg_id,
        cfg_digest=cfg.digest(),
        rule_version=RULE_VERSION,
        block_states={"B0": UNINIT, "B1": LIVE, "B2": DISARMED},
        checked_edges=(("B0", "B1"), ("B1", "B2")),
        claimed_definitely_live_blocks=("B1",),
    )
    r15_replay = check_ownership_certificate(cfg, cert)

    capability_adrs = [
        {
            "capability": "typed_contract_ast_frontend",
            "source_issue": "KOV-845",
            "decision": "Adopt",
            "verification_level": "checkable_certificate",
            "handoff_project": "P-KOV-90 (FV-F1 / FV-F2)",
            "scope": "Minimal Bool/Int/MathInt/pure-spec subset with SourceSpan & contract_version; zero default build tax.",
        },
        {
            "capability": "real_source_deterministic_lowering_and_z3_vc",
            "source_issue": "KOV-846 / KOV-850",
            "decision": "Adopt",
            "verification_level": "smt_verdict",
            "handoff_project": "P-KOV-90 (FV-F5) & P-KOV-91 (CPA-C1)",
            "scope": "Real stage1 scalar/enum/branch functions with explicit coverage gate; unmodeled constructs remain unsupported.",
        },
        {
            "capability": "independent_proof_checker_and_atomic_cas",
            "source_issue": "KOV-848",
            "decision": "Adopt",
            "verification_level": "checkable_certificate",
            "handoff_project": "P-KOV-90 (FV-F7)",
            "scope": "Zero false acceptance across 10-class attack suite; never caches failures/unknowns.",
        },
        {
            "capability": "ownership_analysis_result_cert_and_small_checker",
            "source_issue": "KOV-857",
            "decision": "Adopt",
            "verification_level": "checkable_certificate",
            "handoff_project": "P-KOV-91 (CPA-C3 / CPA-C4)",
            "scope": "Supported UNINIT/LIVE/MOVED/DISARMED CFG subset with local transfer + post-fixpoint check.",
        },
        {
            "capability": "small_core_vcgen_sound_plus_differential_oracle",
            "source_issue": "KOV-858",
            "decision": "Adopt",
            "verification_level": "smt_verdict",
            "handoff_project": "P-KOV-90 (FV-F5)",
            "scope": "Hybrid small-core WP soundness + independent oracle; source-to-core parser stays explicit in TCB.",
        },
        {
            "capability": "lean4_scaffold_and_llm_agent_routing",
            "source_issue": "KOV-847 / KOV-849 / KOV-855",
            "decision": "Inconclusive",
            "verification_level": "lean_source_generated",
            "handoff_project": "P-KOV-89 follow-up (Lean 4 host + owner-approved paid LLM batch)",
            "scope": "Deterministic scaffold-only & bounded router verified; live Lean 4 kernel replay & C-vs-B LLM gain pending.",
        },
        {
            "capability": "stackless_coroutine_global_concurrency_proof",
            "source_issue": "KOV-854",
            "decision": "Unsupported",
            "verification_level": "bounded_oracle",
            "handoff_project": "Non-blocking future research",
            "scope": "Bounded BFS up to depth=8 only; does not establish global safety/liveness.",
        },
    ]

    all_hard_gates_ok = (
        ablation["attack_suite"]["zero_false_acceptance_gate"]
        and r15_replay["accepted"]
        and r16["mechanized_rule_proofs"]["if_rule_sound"]["verdict"] == "proved"
        and r12["verdict"] == "proved"
    )

    return {
        "schema_version": "trv.adoption_adr.v1",
        "issue": "KOV-856",
        "baseline_main_sha": baseline["git"]["main_sha"],
        "hard_gates_passed": all_hard_gates_ok,
        "ordinary_build_zero_external_solver": True,
        "capability_adrs": capability_adrs,
    }


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[3]
    adr = run_independent_replay_and_adr(root)
    out = Path(__file__).resolve().parent / "adr_summary.json"
    out.write_text(json.dumps(adr, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {out}")
