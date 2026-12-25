#!/usr/bin/env python3
"""Verification suite for Wave 1 (KOV-1316, KOV-1317), Wave 2 (KOV-1314, KOV-1315, KOV-1318, KOV-1319),
and Wave 3 (KOV-1323, KOV-1327) landed on feat/v050-breaking-compiler-syntax-upgrade."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestWave1ToWave3Kov1314To1327(unittest.TestCase):
    def test_wave1_kov_1316_multi_cb_effects_build_profile_and_composition_root(self) -> None:
        ann_eff = (ROOT / "compiler/annotation_effects.kova").read_text()
        state_core = (ROOT / "compiler/state_core.kova").read_text()
        site_map = (ROOT / "compiler/diagnostics/site_map_manifest.kova").read_text()
        rt_debug = (ROOT / "runtime/native/rt_debug.c").read_text()

        self.assertIn("fn effect_param_selected(", ann_eff)
        self.assertIn("fn check_composition_root_leak(", ann_eff)
        meta_sup = (ROOT / "compiler/parser_meta_ct_support.kova").read_text()
        self.assertIn("check_composition_root_leak(st,", meta_sup)
        self.assertNotIn("effect_param + 1", meta_sup)
        self.assertIn("Unknown != No", state_core)
        self.assertIn("Arena Bump forbidden", state_core)
        self.assertIn("pub struct BuildProfile16B", site_map)
        self.assertIn("pub fn resolve_site_id_checked(", site_map)
        self.assertIn("keel_build_profile_16b_t", rt_debug)
        self.assertIn("_Static_assert(sizeof(keel_build_profile_16b_t) == 16", rt_debug)

    def test_wave1_kov_1317_three_layer_bmeta_and_effect_diff(self) -> None:
        bmeta_emit = (ROOT / "compiler/bmeta_emit.kova").read_text()
        bmeta_manifest = (ROOT / "compiler/bmeta_manifest.kova").read_text()
        cache_store = (ROOT / "compiler/host_artifact_cache_store.kova").read_text()
        effect_diff = (ROOT / "compiler/diagnostics/effect_diff_cli.kova").read_text()

        self.assertIn("l3_abi_anchored_to_l1", bmeta_emit)
        self.assertIn("l1_public_contract", bmeta_manifest)
        self.assertIn("l2_private_impl_summary", bmeta_manifest)
        self.assertIn("l3_entry_abi", bmeta_manifest)
        self.assertIn("pub fn bmeta_needs_downstream_abi_rebuild(", cache_store)
        self.assertIn("pub struct EscapeHatchCounts", effect_diff)
        self.assertIn("pub fn compute_effect_diff(", effect_diff)

    def test_wave2_kov_1314_1315_1318_1319_runtime_and_std_obs(self) -> None:
        obs_stub = (ROOT / "runtime/native/rt_obs_stub.c").read_text()
        flight_recorder = (ROOT / "runtime/native/flight_recorder.inc").read_text()
        flight_watchdog = (ROOT / "runtime/native/flight_watchdog.inc").read_text()
        fatal_core = (ROOT / "runtime/core/fatal.kova").read_text()
        rt_sl = (ROOT / "runtime/native/rt_stackless_pal.c").read_text()
        host_sampler = (ROOT / "runtime/obs/host_sampler_linux.kova").read_text()
        wait_core = (ROOT / "runtime/sync/wait_core.kova").read_text()
        wait_abi = (ROOT / "runtime/sync/wait_core_exports.kova").read_text()
        task_env = (ROOT / "runtime/obs/task_context.kova").read_text()
        wasm_core = (ROOT / "runtime/native/rt_wasm_core.c").read_text()
        std_obs = (ROOT / "std/obs/obs.kova").read_text()

        # KOV-1314
        self.assertIn('#include "flight_recorder.inc"', obs_stub)
        self.assertIn("posix_fallocate", flight_recorder)
        self.assertIn("KEEL_OBS_RECOVERY_RUNNING_SNAPSHOT", flight_recorder)
        self.assertIn("keel_obs_shm_oob_read_ro", flight_recorder)
        self.assertIn("KOVA_OBS_ARITH_OVERFLOW", fatal_core)

        # KOV-1315 (including E0925 zero-std check on runtime/obs/host_sampler_linux.kova)
        self.assertIn("keel_sl_heartbeat_flatten_sites", rt_sl)
        self.assertIn("keel_obs_flight_watchdog_run", flight_watchdog)
        flight_policy = (ROOT / "runtime/obs/flight_watchdog.kova").read_text()
        self.assertIn("flight_classify", flight_policy)
        self.assertNotIn("import std.", host_sampler)
        self.assertIn("pub fn classify_worker_stall(", host_sampler)

        # KOV-1318
        self.assertIn("pub struct WaitIdentity", wait_core)
        self.assertIn("pub fn cleanup_reserve_admit(", wait_core)
        self.assertIn('@export("keel_wait_core_park")', wait_abi)
        self.assertIn('@export("keel_wait_cleanup_reserve_acquire")', wait_abi)

        # KOV-1319
        self.assertIn("pub struct TaskEnvelope64", task_env)
        self.assertIn("KEEL_WASM_MINIMAL", wasm_core)
        self.assertIn("KEEL_TASK_ENVELOPE_BYTES 0u", wasm_core)
        self.assertIn("pub struct InlineFields8", std_obs)
        self.assertIn("OBS_OVERFLOW_LABEL", std_obs)
        self.assertIn("pub struct SelfBoundedLogger", std_obs)

    def test_wave3_kov_1323_std_primitives(self) -> None:
        byte_ch = (ROOT / "std/sync/byte_channel.kova").read_text()
        permit_pool = (ROOT / "std/sync/permit_pool.kova").read_text()
        foreign_lease = (ROOT / "std/sys/foreign_lease.kova").read_text()
        progress = (ROOT / "std/obs/progress.kova").read_text()
        narrow_cap = (ROOT / "std/obs/narrow_cap.kova").read_text()

        self.assertIn("pub struct ByteBoundedChannel[T]", byte_ch)
        self.assertIn("@must_use", byte_ch)
        self.assertIn("pub struct PermitPool", permit_pool)
        self.assertIn("pub fn unattributed_offheap_gap(", foreign_lease)
        self.assertIn("pub struct ProgressProvider", progress)
        self.assertIn("pub struct ConnCap", narrow_cap)
        self.assertIn("pub struct SharedRetryBudget", narrow_cap)
        self.assertNotIn("std.obs.narrow_cap", progress)

    def test_wave3_kov_1327_scheduler_runtime(self) -> None:
        build_dir = os.environ.get("KOVA_TEST_BUILD_DIR")
        if not build_dir:
            build_root = ROOT / "build"
            inventories = [build_root / "CTestTestfile.cmake", *build_root.glob("*/CTestTestfile.cmake")]
            carrier_name = "kova_rt_carrier_sched_tests" + (".exe" if os.name == "nt" else "")
            carriers = [inventory.parent / carrier_name for inventory in inventories if inventory.is_file()]
            built_carriers = [carrier for carrier in carriers if carrier.is_file()]
            if not built_carriers:
                self.fail(
                    "No scheduler CTest build found. Build kova and kova_rt_carrier_sched_tests "
                    "in a configured build directory and point KOVA_TEST_BUILD_DIR to it."
                )
            build_dir = str(max(built_carriers, key=lambda path: (path.stat().st_mtime_ns, path)).parent)

        # The carrier suite drives the production C scheduler. The Keel
        # conformance fixture compiles and exercises rt.sched.core directly.
        for name in ("kova_rt_carrier_sched_tests", "kova_rt_wait_core_races"):
            with self.subTest(name=name):
                proc = subprocess.run(
                    ["ctest", "--test-dir", build_dir, "--output-on-failure",
                     "--no-tests=error", "-R", f"^{name}$"],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_gcc_compiles_all_modified_c_runtime_units_cleanly(self) -> None:
        c_units = [
            "runtime/native/rt_debug.c",
            "runtime/native/rt_obs_stub.c",
            "runtime/native/rt_async_frame_pal.c",
            "runtime/native/rt_heartbeat.c",
            "runtime/native/rt_stackless_pal.c",
            "runtime/native/rt_carrier.c",
            "runtime/native/rt_sched.c",
            "runtime/native/rt_wasm_core.c",
        ]
        for unit in c_units:
            out_obj = f"/tmp/check_{pathlib.Path(unit).stem}.o"
            try:
                proc = subprocess.run(
                    [
                        "gcc", "-std=c11", "-Wall", "-Wextra", "-Wno-unused-parameter",
                        "-I", "runtime/abi/include", "-I", "runtime/native",
                        "-c", unit, "-o", out_obj,
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, f"gcc failed on {unit}: {proc.stderr}")
            finally:
                pathlib.Path(out_obj).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
