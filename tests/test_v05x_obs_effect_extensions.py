#!/usr/bin/env python3
"""Comprehensive verification suite for KOV-1329:
13 v0.5.x Unified Observability & Static Effect Extensions, 4 Performance Traps,
KOV-1322 3 Hard Budgets, and Wave A.5 Cross-Process PROT_READ Postmortem Slices.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestV05xObsEffectExtensions13(unittest.TestCase):
    def test_01_w_lock_sync_lock_guard_lexical_no_suspend(self) -> None:
        ann = (ROOT / "compiler/annotations.keel").read_text()
        sc = (ROOT / "compiler/state_core.keel").read_text()
        sema_lg = (ROOT / "compiler/sema_lock_guard.keel").read_text()
        locks = (ROOT / "std/sync/locks.keel").read_text()
        sync_lg = (ROOT / "std/sync/sync_lock_guard.keel").read_text()

        self.assertIn('"sync_lock_guard"', ann)
        self.assertIn("DECL_SYNC_LOCK_GUARD", sc)
        self.assertIn("check_live_sync_lock_guards", sc)
        self.assertIn("suspend chain: ", sc)
        self.assertIn('"E0975"', sc)
        self.assertIn("lock_guard_exit_block", sema_lg)
        self.assertIn("lock_guard_explicit_release", sema_lg)
        self.assertIn("pub fn unlock(move self)", locks)
        self.assertIn("@sync_lock_guard", sync_lg)
        self.assertIn("pub fn unlock(move self)", sync_lg)
        # Ensure research-only annotations are never leaked prematurely into production compiler
        self.assertNotIn('"no_block"', ann)
        self.assertNotIn('"no_panic"', ann)

    def test_02_w_time_tiered_pal_clamping_and_duration_unification(self) -> None:
        dur = (ROOT / "std/time/duration.keel").read_text()
        tfile = (ROOT / "std/time/time.keel").read_text()
        rt_io = (ROOT / "runtime/native/rt_io.c").read_text()

        self.assertIn("pub struct Duration", dur)
        self.assertIn("pub struct MonoInstant", dur)
        self.assertIn("to_pal_timespec_clamped", dur)
        self.assertIn("to_pal_micros_clamped", dur)
        self.assertIn("to_pal_legacy_millis_clamped", dur)
        self.assertNotIn("pub struct Duration", tfile)
        self.assertIn("keel_pal_epoll_wait_tiered", rt_io)
        self.assertIn("SYS_epoll_pwait2", rt_io)

    def test_03_clockcap_rngcap_and_invariant_fatal_packet_v1(self) -> None:
        caps = (ROOT / "std/contracts/sim_caps.keel").read_text()
        dbg = (ROOT / "runtime/native/rt_debug.c").read_text()
        obs_h = (ROOT / "runtime/abi/include/keel/runtime/rt_obs_stub.h").read_text()

        self.assertIn("@repr(.transparent)\npub struct ClockCap", caps)
        self.assertIn("@repr(.transparent)\npub struct RngCap", caps)
        self.assertIn('@no_alloc\n@no_suspend\nextern "C" fn keel_sim_cap_clock_now_ns', caps)
        self.assertIn("check_scalar_invariant_oob", caps)
        self.assertIn("keel_sim_cap_clock_now_ns", dbg)
        self.assertIn("keel_sim_cap_rng_next_u64", dbg)
        self.assertIn("keel_sim_cap_invariant_fatal", dbg)
        self.assertIn("chaos_seed", obs_h)
        self.assertIn("transcript_hash", obs_h)
        self.assertIn("build_id_fold32", obs_h)

    def test_04_w_err_16b_scalar_site_ring_and_e0925_isolation(self) -> None:
        werr = (ROOT / "runtime/obs/err_breadcrumbs.keel").read_text()
        self.assertIn("pub struct ErrBreadcrumbRing16", werr)
        self.assertIn("err_breadcrumbs_record_site", werr)
        self.assertNotIn("import std.", werr)

    def test_05_c_unknown_escape_hatch_diff_and_c_explain_bmeta_cli_dispatch(self) -> None:
        ediff = (ROOT / "compiler/diagnostics/effect_diff_cli.keel").read_text()
        expl = (ROOT / "compiler/cli/explain.keel").read_text()
        dcli = (ROOT / "compiler/driver_cli.keel").read_text()
        s1_drv = (ROOT / "compiler/keelc_s1_driver.keel").read_text()

        self.assertIn("--top-unknowns", ediff)
        self.assertIn("lossy_to", ediff)
        self.assertIn("wrapping_", ediff)
        self.assertIn("rank_top_unknown_blockers", ediff)
        self.assertIn("format_effect_diff_report_json", ediff)
        self.assertIn("build_explain_report_from_l2_bmeta", expl)
        self.assertIn("MVS_IMPLICIT_COPY_WARN_BYTES: i64 = 256", expl)
        self.assertIn('"explain"', dcli)
        self.assertIn('plan.command == "explain"', s1_drv)
        self.assertIn('plan.command == "diff"', s1_drv)

    def test_06_r_boot_r_spin_r_frag_r_holder_s_subbucket_s_netslow_s_digest(self) -> None:
        obs_h = (ROOT / "runtime/abi/include/keel/runtime/rt_obs_stub.h").read_text()
        sync_h = (ROOT / "runtime/abi/include/keel/runtime/rt_sync.h").read_text()
        fl = (ROOT / "std/mem/foreign_lease.keel").read_text()
        ns = (ROOT / "std/net/slowpath_diag.keel").read_text()
        insp_k = (ROOT / "cmd/kova_inspect/main.keel").read_text()
        insp_c = (ROOT / "cmd/kova_inspect/kova_inspect_linux.c").read_text()

        self.assertIn("sizeof(keel_boot_contract_header_v1_t) == 512", obs_h)
        self.assertIn("sizeof(keel_carrier_heartbeat_128b_t) == 128", obs_h)
        self.assertIn("keel_carrier_hb128_publish_tasks_relaxed", obs_h)
        self.assertIn("allocator_fragmentation_bytes", obs_h)
        self.assertIn("sizeof(keel_mutex_holder64_t) == 64", sync_h)
        self.assertIn("FOREIGN_SUB_BUCKET_COUNT: u8 = 16", fl)
        self.assertIn("pub fn register_foreign(mut self", fl)
        self.assertIn("unattributed_offheap_gap_bytes", fl)
        self.assertIn("NET_DIAG_CLASS_KEEPALIVE_LATE_FIN_RACE", ns)
        self.assertIn("keel_net_probe_tcp_info_pack_a", ns)
        self.assertIn("CompletenessContractV1", insp_k)
        self.assertIn("PROT_READ", insp_c)

    def test_07_real_linux_benchmarks_4_traps_kov1322_budgets_and_wave_a5_slices(self) -> None:
        runner = _load_module("run_ext13_benchmarks", "benchmarks/b12_err_obs_overhead/run_ext13_benchmarks.py")
        gate = _load_module("p0_step1_gate", "benchmarks/b12_err_obs_overhead/p0_step1_gate.py")

        rep = runner.run_all_benchmarks_and_slices()
        bench = rep["benchmarks"]
        audit = rep["objdump_audit"]
        wasm = rep["wasm_minimal_budget"]
        slices = rep["wave_a5_slices"]

        # KOV-1322 3 Hard Budgets fed with real measured data
        p0 = gate.evaluate_step1_static_and_contract_gates(
            measured_fast_path_extra_insns=audit["fast_path_extra_insns"],
            measured_overhead_pct=bench["kov1322_budgets"]["always_on_overhead_pct"],
            measured_wasm_l0_bytes=wasm["rt_obs_stub_wasm_min_bytes"],
        )
        self.assertTrue(p0.zero_fast_path_extra_insns)
        self.assertTrue(p0.always_on_overhead_within_2pct)
        self.assertTrue(p0.wasm_l0_zero_byte_envelope_fold)
        self.assertTrue(p0.linux_oob_shm_recovery_contract)

        # Trap 1: W-Time tiered clamp beats legacy 1ms clamp by >3x and avoids epoll_wait(0) spin
        self.assertGreater(bench["trap1_wtime"]["zero_ms_polls_in_10ms"], 1000)
        self.assertLess(bench["trap1_wtime"]["tiered_pwait2_50us_p50_us"], 500.0)
        self.assertGreater(bench["trap1_wtime"]["legacy_1ms_p50_us"], 950.0)

        # Trap 2: R-Spin 128B single-writer relaxed eliminates lock prefix & beats 64B lock xaddq
        self.assertEqual(audit["rspin_landed_lock_prefix_count"], 0)
        self.assertGreater(bench["trap2_rspin"]["speedup_ratio"], 2.0)

        # Trap 3: R-Holder same-64B-line CAS-first cuts fast-path instructions & beats 2-line pre-CAS on sharded table
        self.assertLess(audit["rholder_landed_fastpath_insns"], audit["rholder_trap_fastpath_insns"])
        self.assertEqual(bench["trap3_rholder"]["self_reentrant_intercepted"], 1)
        self.assertGreater(bench["trap3_rholder"]["speedup_ratio"], 1.10)

        # Trap 4: S-NetSlow 0 fast-path getsockopt beats per-IO getsockopt & captures real EOF TCP_INFO
        self.assertGreater(bench["trap4_snetslow"]["throughput_gain_ratio"], 1.08)
        self.assertGreater(bench["trap4_snetslow"]["captured_local_port"], 0)

        # Wave A.5 live cross-process PROT_READ postmortem slices
        self.assertEqual(slices["deadlock_abba"]["verdict"], "deadlock_cycle_detected")
        self.assertEqual(slices["sub_5ms_livelock"]["verdict"], "sub_5ms_empty_spin_livelock")
        self.assertEqual(slices["invariant_fatal"]["verdict"], "invariant_fatal_violation")
        self.assertEqual(slices["torn_seqlock_negative"]["verdict"], "unknown")
        self.assertFalse(slices["torn_seqlock_negative"]["completeness_contract"]["attribution_permitted"])
        self.assertTrue(slices["boot_o0_and_quota_inversion"]["boot_contract"]["degraded_o0"])
        self.assertTrue(slices["boot_o0_and_quota_inversion"]["boot_contract"]["quota_inversion"])


if __name__ == "__main__":
    unittest.main()
