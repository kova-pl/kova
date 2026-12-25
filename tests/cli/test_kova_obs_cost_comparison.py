"""Deterministic E2E CTest for KOV-304 OBS Cost Comparison & Safety-Preservation Harness.

Validates:
  - Fixed-toolchain, fixed-workload 3-mode comparison (`obs_off`, `obs_always_on_default`, `obs_active_capture`)
  - All 3 stress/edge sub-scenarios (`slow_exporter_backpressure`, `low_sampling_rate`, `cancellation_storm`)
  - Safety-preservation under `--obs=off` (positive & negative bounds/borrow/memory/cancel checks)
  - Structured JSON + Markdown cost ledger schema & environment metadata
  - Honest variance/CV noise detection (`needs_retest` / `noise_detected`) without flaky wall-clock assertions
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "benchmarks" / "obs_cost_comparison" / "run.py"

SPEC = importlib.util.spec_from_file_location("obs_cost_comparison_runner", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)


def resolve_kova_bin() -> Path:
    explicit = os.environ.get("KOVA_BIN")
    if explicit:
        return Path(explicit).expanduser().resolve()
    return RUNNER.detect_kova_binary(None)


class NoiseDetectionUnitTests(unittest.TestCase):
    def _make_mode(self, throughputs: list[float], p50s: list[float], p99s: list[float]) -> dict:
        return {
            "sample_size_n": len(throughputs),
            "throughput_ops_per_sec": RUNNER.metric_stats(throughputs),
            "latency_ns": {
                "p50_ns": RUNNER.metric_stats(p50s),
                "p99_ns": RUNNER.metric_stats(p99s),
            },
        }

    def test_quiet_samples_produce_clean_verdict(self) -> None:
        modes = {
            "obs_off": self._make_mode([100_000.0, 101_000.0, 99_500.0, 100_200.0], [1000.0, 1010.0, 995.0, 1005.0], [2000.0, 2050.0, 1980.0, 2020.0]),
            "obs_always_on_default": self._make_mode([99_000.0, 99_500.0, 98_800.0, 99_200.0], [1010.0, 1020.0, 1005.0, 1015.0], [2100.0, 2120.0, 2080.0, 2090.0]),
            "obs_active_capture": self._make_mode([80_000.0, 80_500.0, 79_800.0, 80_200.0], [1250.0, 1260.0, 1240.0, 1255.0], [2500.0, 2550.0, 2480.0, 2520.0]),
        }
        noise = RUNNER.assess_noise(modes, cv_threshold=0.15, tail_cv_threshold=0.35)
        self.assertFalse(noise["noise_detected"])
        self.assertFalse(noise["needs_retest"])
        self.assertEqual(noise["verdict"], "clean")
        self.assertEqual(noise["noisy_metrics"], [])
        self.assertLess(noise["max_observed_cv"], 0.05)

    def test_noisy_samples_flag_needs_retest(self) -> None:
        modes = {
            "obs_off": self._make_mode([100_000.0, 40_000.0, 110_000.0, 105_000.0], [1000.0, 2500.0, 950.0, 980.0], [2000.0, 9000.0, 2100.0, 2050.0]),
            "obs_always_on_default": self._make_mode([99_000.0, 99_500.0, 98_800.0, 99_200.0], [1010.0, 1020.0, 1005.0, 1015.0], [2100.0, 2120.0, 2080.0, 2090.0]),
            "obs_active_capture": self._make_mode([80_000.0, 80_500.0, 79_800.0, 80_200.0], [1250.0, 1260.0, 1240.0, 1255.0], [2500.0, 2550.0, 2480.0, 2520.0]),
        }
        noise = RUNNER.assess_noise(modes, cv_threshold=0.15, tail_cv_threshold=0.35)
        self.assertTrue(noise["noise_detected"])
        self.assertTrue(noise["needs_retest"])
        self.assertEqual(noise["verdict"], "needs_retest")
        flagged_metrics = {(m["mode"], m["metric"]) for m in noise["noisy_metrics"]}
        self.assertIn(("obs_off", "throughput_ops_per_sec"), flagged_metrics)
        self.assertIn(("obs_off", "p50_ns"), flagged_metrics)
        self.assertIn(("obs_off", "p99_ns"), flagged_metrics)
        self.assertGreater(noise["max_observed_cv"], 0.15)

    def test_single_round_edge_case_is_safe(self) -> None:
        modes = {
            "obs_off": self._make_mode([100_000.0], [1000.0], [2000.0]),
        }
        noise = RUNNER.assess_noise(modes)
        self.assertFalse(noise["noise_detected"])
        self.assertFalse(noise["needs_retest"])
        self.assertEqual(noise["max_observed_cv"], 0.0)

    def test_markdown_renderer_surfaces_noise_verdict(self) -> None:
        base_mode = {
            "sample_size_n": 2,
            "ops_per_round": 100,
            "throughput_ops_per_sec": RUNNER.metric_stats([1000.0, 1000.0]),
            "latency_ns": {
                "p50_ns": RUNNER.metric_stats([1000.0, 1000.0]),
                "p99_ns": RUNNER.metric_stats([2000.0, 2000.0]),
                "p999_ns": RUNNER.metric_stats([3000.0, 3000.0]),
            },
            "peak_rss_bytes": {"median": 1048576},
            "drop_accounting": {"emitted_events": 10, "dropped_events": 0, "exported_events": 10, "drop_rate": 0.0},
            "deltas_vs_obs_off": {"throughput_pct": 0.0},
            "cleanup_audit": {"created": 4, "dropped": 4, "double_drops": 0},
            "stride": 100,
            "sampling_rate_ppm": 10_000,
            "admitted_count": 1,
            "drop_denominator": 100,
            "observed_sample_rate": 0.01,
            "channel_capacity": 16,
            "non_blocking_bounded_drop": True,
            "ring_conserved": True,
        }
        ledger = {
            "schema_version": RUNNER.SCHEMA_VERSION,
            "environment": {
                "os_name": "TestOS", "os_release": "1.0", "machine": "arm64",
                "cpu_model": "TestCPU", "logical_cpus": 4, "memory_bytes": 1024 * 1024,
                "git_head_sha": "deadbeef", "git_dirty": False,
                "kova_sha256": "0" * 64, "build_flags": ["-O2"], "timestamp_utc": "2026-01-01T00:00:00Z",
            },
            "config": {"rounds": 2, "warmup_rounds": 0, "ops_per_round": 100},
            "modes": {m: base_mode for m in RUNNER.CORE_MODES},
            "stress_scenarios": {
                "slow_exporter_backpressure": base_mode,
                "low_sampling_rate": {s: base_mode for s, _ in RUNNER.LOW_SAMPLING_STRATA},
                "cancellation_storm": {m: base_mode for m in RUNNER.CORE_MODES},
            },
            "safety_preservation": {"obs_off_verified": True, "obs_symbols_stripped": True, "passed_count": 1, "total_count": 1, "checks": []},
            "noise_assessment": {"noise_detected": True, "needs_retest": True, "cv_threshold": 0.15, "tail_cv_threshold": 0.35, "max_observed_cv": 0.42, "noisy_metrics": [{"scope": "core_modes", "mode": "obs_off", "metric": "p50_ns", "cv": 0.42, "threshold": 0.15}], "verdict": "needs_retest"},
        }
        noisy_md = RUNNER.render_markdown_ledger(ledger)
        self.assertIn("NEEDS RETEST", noisy_md)
        self.assertIn("42.00%", noisy_md)
        ledger["noise_assessment"] = {"noise_detected": False, "needs_retest": False, "cv_threshold": 0.15, "tail_cv_threshold": 0.35, "max_observed_cv": 0.01, "noisy_metrics": [], "verdict": "clean"}
        clean_md = RUNNER.render_markdown_ledger(ledger)
        self.assertIn("CLEAN", clean_md)


class SymbolInspectionFallbackTests(unittest.TestCase):
    def test_windows_returns_none(self) -> None:
        binary = Path("app.exe")
        with mock.patch.object(RUNNER.os, "name", "nt"):
            self.assertIsNone(RUNNER.inspect_binary_symbols(binary))

    def test_empty_stdout_nm_returns_none(self) -> None:
        binary = Path("app")
        fake_proc = subprocess.CompletedProcess(
            args=["nm", "app"], returncode=0, stdout="", stderr="nm: app: no symbols\n"
        )
        with mock.patch.object(RUNNER.os, "name", "posix"):
            with mock.patch.object(RUNNER.shutil, "which", return_value="/usr/bin/nm"):
                with mock.patch.object(RUNNER.subprocess, "run", return_value=fake_proc):
                    self.assertIsNone(RUNNER.inspect_binary_symbols(binary))

    def test_populated_nm_stdout_extracts_obs_symbols(self) -> None:
        binary = Path("app")
        fake_proc = subprocess.CompletedProcess(
            args=["nm", "app"],
            returncode=0,
            stdout="0000000100001000 T _kova_obs_ring_freeze\n0000000100001020 T _kova_exec_bind_worker\n",
            stderr="",
        )
        with mock.patch.object(RUNNER.os, "name", "posix"):
            with mock.patch.object(RUNNER.shutil, "which", return_value="/usr/bin/nm"):
                with mock.patch.object(RUNNER.subprocess, "run", return_value=fake_proc):
                    syms = RUNNER.inspect_binary_symbols(binary)
                    self.assertEqual(syms, {"kova_obs_ring_freeze", "kova_exec_bind_worker"})


class KovaObsCostComparisonHarnessE2E(unittest.TestCase):
    def test_e2e_smoke_harness_schema_stress_and_safety(self) -> None:
        kova = resolve_kova_bin()
        with tempfile.TemporaryDirectory(prefix="kova_obs_cost_ctest_") as tmp:
            out_dir = Path(tmp) / "ledger"
            cmd = [
                sys.executable,
                "-B",
                str(RUNNER_PATH),
                "--kova",
                str(kova),
                "--out-dir",
                str(out_dir),
                "--smoke",
            ]
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=240,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(
                res.returncode,
                0,
                f"Harness failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
            )

            json_path = out_dir / "obs_cost_ledger.json"
            md_path = out_dir / "obs_cost_ledger.md"
            self.assertTrue(json_path.is_file(), "obs_cost_ledger.json was not written")
            self.assertTrue(md_path.is_file(), "obs_cost_ledger.md was not written")

            ledger = json.loads(json_path.read_text(encoding="utf-8"))
            md_text = md_path.read_text(encoding="utf-8")

            # 1. Schema & environment metadata
            self.assertEqual(ledger["schema_version"], "kova.obs.cost_ledger.v1")
            self.assertEqual(ledger["issue"], "KOV-304")
            env = ledger["environment"]
            for key in ("os_name", "machine", "cpu_model", "logical_cpus", "git_head_sha", "kova_sha256", "build_flags", "timestamp_utc"):
                self.assertIn(key, env)
                self.assertTrue(env[key], f"environment.{key} must be non-empty")

            # 2. All 3 core OBS operating modes
            modes = ledger["modes"]
            for mode in ("obs_off", "obs_always_on_default", "obs_active_capture"):
                self.assertIn(mode, modes)
                m = modes[mode]
                self.assertEqual(m["sample_size_n"], 2)
                self.assertGreater(m["ops_per_round"], 0)
                self.assertGreater(m["throughput_ops_per_sec"]["median"], 0.0)
                lat = m["latency_ns"]
                p50 = lat["p50_ns"]["median"]
                p99 = lat["p99_ns"]["median"]
                p999 = lat["p999_ns"]["median"]
                max_ns = lat["max_ns"]["median"]
                self.assertGreaterEqual(p50, 0.0)
                self.assertLessEqual(p50, p99)
                self.assertLessEqual(p99, p999)
                self.assertLessEqual(p999, max_ns)
                if os.name != "nt":
                    self.assertIsNotNone(m["peak_rss_bytes"]["median"])
                    self.assertGreater(m["peak_rss_bytes"]["median"], 0)
                drop = m["drop_accounting"]
                self.assertGreaterEqual(drop["drop_rate"], 0.0)
                self.assertLessEqual(drop["drop_rate"], 1.0)
                self.assertIn("deltas_vs_obs_off", m)

            self.assertEqual(modes["obs_off"]["drop_accounting"]["emitted_events"], 0)
            self.assertFalse(modes["obs_off"]["drop_accounting"]["ring_frozen"])
            self.assertGreater(modes["obs_active_capture"]["drop_accounting"]["emitted_events"], 0)
            self.assertGreater(modes["obs_active_capture"]["drop_accounting"]["captured_events"], 0)
            self.assertGreater(modes["obs_active_capture"]["drop_accounting"]["exported_events"], 0)
            self.assertGreaterEqual(modes["obs_active_capture"]["drop_accounting"]["active_windows_opened"], 1)
            self.assertTrue(modes["obs_active_capture"]["drop_accounting"]["ring_frozen"])

            # 3. Stress sub-scenarios
            stress = ledger["stress_scenarios"]

            # 3a. Slow exporter backpressure
            slow = stress["slow_exporter_backpressure"]
            self.assertTrue(slow["non_blocking_bounded_drop"])
            self.assertTrue(slow["ring_conserved"])
            self.assertGreater(slow["drop_accounting"]["dropped_events"], 0)
            self.assertGreater(slow["drop_accounting"]["drop_rate"], 0.0)
            self.assertGreater(slow["throughput_ops_per_sec"]["median"], 0.0)

            # 3b. Low sampling rate
            low_samp = stress["low_sampling_rate"]
            for stratum in ("off_0pct", "low_1pct", "always_100pct"):
                self.assertIn(stratum, low_samp)
                entry = low_samp[stratum]
                self.assertEqual(entry["admitted_count"] + entry["suppressed_count"], entry["drop_denominator"])
            self.assertEqual(low_samp["off_0pct"]["sampling_rate_ppm"], 0)
            self.assertEqual(low_samp["off_0pct"]["admitted_count"], 0)
            self.assertEqual(low_samp["low_1pct"]["sampling_rate_ppm"], 10_000)
            self.assertEqual(low_samp["low_1pct"]["sample_denominator"], 100)
            self.assertAlmostEqual(low_samp["low_1pct"]["observed_sample_rate"], 0.01, places=3)
            self.assertEqual(low_samp["always_100pct"]["sampling_rate_ppm"], 1_000_000)
            self.assertEqual(low_samp["always_100pct"]["admitted_count"], low_samp["always_100pct"]["drop_denominator"])

            # 3c. Cancellation storm across all 3 modes
            cancel = stress["cancellation_storm"]
            for mode in ("obs_off", "obs_always_on_default", "obs_active_capture"):
                self.assertIn(mode, cancel)
                ca = cancel[mode]["cleanup_audit"]
                self.assertTrue(ca["clean_resource_cleanup"])
                self.assertGreater(ca["created"], 0)
                self.assertEqual(ca["created"], ca["dropped"])
                self.assertEqual(ca["double_drops"], 0)
                self.assertEqual(ca["canceled_tasks"], ca["created"])
                self.assertEqual(ca["errdefer_hits"], ca["created"])

            # 4. Safety-preservation under OBS-off (explicit positive + negative checks)
            safety = ledger["safety_preservation"]
            self.assertTrue(safety["obs_off_verified"])
            self.assertGreaterEqual(safety["total_count"], 12)
            self.assertEqual(safety["passed_count"], safety["total_count"])
            if safety["obs_symbols_stripped"] is not None:
                self.assertTrue(safety["obs_symbols_stripped"])
            kinds = {c["kind"] for c in safety["checks"]}
            self.assertEqual(kinds, {"positive", "negative"})
            by_name = {c["name"]: c for c in safety["checks"]}
            for required_check in (
                "bounds_in_range_positive",
                "slice_oob_runtime_trap",
                "fixed_array_oob_runtime_trap",
                "scope_arena_stale_handle_aba",
                "scope_arena_cap_bound",
                "object_pool_borrow_conflict",
                "object_pool_stale_handle_aba",
                "task_cancel_cleanup_positive",
                "task_cancel_propagation",
                "runtime_trap_isolate_active",
            ):
                self.assertIn(required_check, by_name)
                self.assertTrue(by_name[required_check]["passed"], f"{required_check} failed")

            # 5. Noise assessment structure (honest flag, never flaky pass/fail in CTest)
            noise = ledger["noise_assessment"]
            self.assertIsInstance(noise["noise_detected"], bool)
            self.assertEqual(noise["needs_retest"], noise["noise_detected"])
            self.assertIn(noise["verdict"], ("clean", "needs_retest"))

            # 6. Markdown ledger sanity
            for token in (
                "KOV-304 OBS Cost Comparison",
                "`obs_off`",
                "`obs_always_on_default`",
                "`obs_active_capture`",
                "Slow Exporter / Slow Consumer Backpressure",
                "Low Sampling Rate Accounting",
                "Cancellation Storm Pressure",
                "Safety-Preservation Under OBS Off",
                "Honest Noise Assessment",
            ):
                self.assertIn(token, md_text)


if __name__ == "__main__":
    unittest.main()
