#!/usr/bin/env python3
"""Unit tests for E0-WEB-STAB-PGO (KOV-763): External-Scenario Web Stability &
Agent-Driven PGO Annotation Closed Loop."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest

from research.e0_web_stability_agent_pgo.run_web_stability_agent_pgo import (
    CXX,
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_web_stability_agent_pgo_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


CPP_UNIT_HARNESS = r"""
#include "keel/obs/agent_pgo_advisor.hpp"
#include <cassert>

int main() {
    using namespace keel::obs;

    // 1. AtomicAdmissionGate enforces bounded concurrency and tracks shed count
    AtomicAdmissionGate gate(2);
    assert(gate.try_acquire());
    assert(gate.try_acquire());
    assert(!gate.try_acquire());
    assert(gate.shed_count() == 1);
    assert(gate.peak_count() == 2);
    gate.release();
    assert(gate.try_acquire());
    gate.release();
    gate.release();
    assert(gate.active_count() == 0);

    // 2. ExchangeProgressGuard catches Slowloris 1B drip despite sliding idle_ns < 5s
    ExchangeDeadlinePolicy pol{
        .idle_timeout_ns = 5'000'000'000ULL,
        .max_exchange_ns = 2'000'000'000ULL,
        .rate_grace_ns = 200'000'000ULL,
        .min_bytes_per_sec = 4096ULL,
    };
    ExchangeProgressGuard slow_guard(0, pol);
    assert(slow_guard.on_chunk(80'000'000ULL, 1) == ExchangeCheckStatus::Ok);
    assert(slow_guard.on_chunk(160'000'000ULL, 1) == ExchangeCheckStatus::Ok);
    // At 240ms (>= 200ms grace), 3 bytes == 12.5 B/s < 4096 B/s -> evicted!
    assert(slow_guard.on_chunk(240'000'000ULL, 1) == ExchangeCheckStatus::SlowlorisBelowMinRate);

    // 3. BimodalConnectionArena hysteresis keeps burst fast and trims after quiet window
    BimodalConnectionArena arena(32768, 262144, 4);
    uint8_t* p1 = arena.alloc(131072, 64);
    assert(p1 != nullptr);
    p1[130000] = 42;
    arena.reset_exchange();
    assert(arena.cold_page_trims() == 0);  // Hysteresis protects immediate next burst
    for (int i = 0; i < 4; ++i) {
        uint8_t* small = arena.alloc(256, 64);
        assert(small != nullptr);
        arena.reset_exchange();
    }
    assert(arena.cold_page_trims() == 1);
    assert(arena.resident_ceiling_bytes() == 32768);

    // 4. ShardedDrainTracker tracks active and quiescent states without global mutex
    ShardedDrainTracker<8> drain;
    assert(drain.try_enter_exchange(3));
    assert(!drain.is_quiescent());
    drain.leave_exchange(3);
    assert(drain.is_quiescent());
    drain.begin_drain();
    assert(!drain.try_enter_exchange(3));

    // 5. AgentPgoAdvisor & StabilityRatchetGate invariants
    AgentPgoAdvisor advisor;
    FunctionTelemetrySample waf_fn{
        .symbol = "waf_guard",
        .profiled_cfg_hash = 0x1234ULL,
        .current_cfg_hash = 0x1234ULL,
        .normal_calls = 0,
        .adversarial_calls = 3200,
        .normal_total_requests = 10000,
        .adversarial_total_requests = 10000,
        .ir_inst_count = 48,
        .heap_allocs_observed = 0,
        .may_suspend = false,
    };
    auto waf_patch = advisor.evaluate_function(waf_fn);
    assert(waf_patch.rationale == PatchRationale::AdversarialWarmGuardNoCold);
    // Must never contain @cold!
    assert(waf_patch.to_kovar_attribute_prefix().find("@cold") == std::string::npos);

    StabilityRatchetGate ratchet;
    RegimeLatencySummary base_n{1000000, 1000, 3000, 8000, 15000};
    RegimeLatencySummary base_a{800000, 1200, 4000, 10000, 20000};
    RegimeLatencySummary cand_bad_adv{750000, 1300, 5000, 12500, 30000};
    auto rej = ratchet.evaluate(true, true, base_n, base_a, 20000, base_n, cand_bad_adv, 20200);
    assert(!rej.accepted && rej.code == RatchetRejectCode::AdversarialP999Regression);

    RegimeLatencySummary cand_bloat{1150000, 900, 2800, 7500, 14000};
    auto rej_size = ratchet.evaluate(true, true, base_n, base_a, 20000, cand_bloat, base_a, 25000);
    assert(!rej_size.accepted && rej_size.code == RatchetRejectCode::CodeSizeBudgetExceeded);

    return 0;
}
"""


class TestE0WebStabilityAgentPgo(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads(
            (MOD_DIR / "web_stability_agent_pgo_oracle_report.json").read_text(encoding="utf-8")
        )
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["train_holdout_disjoint"])
        self.assertTrue(oracle["digest_match_all_four"])
        self.assertTrue(oracle["agent_advisor"]["stale_cfg_hash_rejected_ok"])
        self.assertTrue(oracle["agent_advisor"]["blind_pgo_ratchet_rejected_ok"])
        self.assertTrue(oracle["live_ratchet_d_vs_b"]["accepted"])
        self.assertFalse(oracle["live_ratchet_c_blind_rejected"]["accepted"])
        self.assertGreater(oracle["llvm_remarks_captured_count"], 0)
        self.assertLessEqual(
            oracle["holdout_snapshot"]["W1_bimodal_keepalive"]["D_hardened_agent_driven_pgo"][
                "final_resident_ceiling_bytes"
            ],
            65536,
        )

        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_cpp23_header_primitives_and_ratchet_contracts(self) -> None:
        work = Path.home() / ".cache" / "test_e0_web_stab_cpp_unit"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            src = work / "unit.cpp"
            exe = work / "unit"
            src.write_text(CPP_UNIT_HARNESS, encoding="utf-8")
            subprocess.run(
                [CXX, "-std=c++23", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{REPO_ROOT / 'include'}", str(src), "-o", str(exe)],
                check=True,
            )
            subprocess.run([str(exe)], check=True)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_live_llvm_agent_pgo_and_chaos_oracle(self) -> None:
        work = Path.home() / ".cache" / "test_e0_web_stab_live"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_web_stability_agent_pgo_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["live_ratchet_d_vs_b"]["accepted"])
            self.assertFalse(res["live_ratchet_c_blind_rejected"]["accepted"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
