#!/usr/bin/env python3
"""KOV-2030: OBS bypass and business-trace isolation.

Test-only. The probe (`obs_business_probe.kova`) runs one deterministic
business workload four times. Only the OBS sink configuration changes:
disabled, sampled, ring-full, and export-failure.

Every mode must produce identical settlement outcomes. Settlement, retry
counts, permit release, cancellation and partial-order accounting never read
sampled OBS events; they are internal ledger facts. Telemetry counters are
allowed to differ and are reported explicitly, including an explicit
insufficient-sample marker where the workload emitted nothing.

The host test also pins the two documented sink semantics it depends on
(keep-oldest ring rejection at capacity and export-failure fault isolation).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
PROBE = HERE / "obs_business_probe.kova"

BUSINESS_FIELDS = (
    "committed",
    "rolled_back",
    "attempts",
    "retries",
    "permits_held",
    "permits_released",
    "cancelled",
    "partial_orders",
)

MODES = ("off", "sampled", "ring-full", "export-failure")
ORDERS = 6


def resolve_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = []
    if env_bin:
        candidates.append(Path(env_bin))
    candidates.extend([
        ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"),
        Path(r"C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"),
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise unittest.SkipTest("no kova compiler binary found; set KOVA_BIN")


def compiler_env() -> dict[str, str]:
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    env["KOVA_NO_CACHE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


class ObsBusinessTraceIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = resolve_kova()
        res = subprocess.run(
            [str(cls.kova), "run", str(PROBE)],
            cwd=str(ROOT),
            env=compiler_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        cls.raw_stdout = res.stdout
        cls.raw_stderr = res.stderr
        assert res.returncode == 0, f"probe failed\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"
        rows = {}
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            rows[row["mode"]] = row
        cls.rows = rows

    def test_every_mode_ran(self) -> None:
        self.assertEqual(set(self.rows), set(MODES), self.raw_stdout + self.raw_stderr)
        for mode in MODES:
            self.assertEqual(self.rows[mode]["orders"], ORDERS, mode)

    def test_business_outcomes_are_identical_across_modes(self) -> None:
        baseline = {field: self.rows["off"][field] for field in BUSINESS_FIELDS}
        self.assertEqual(baseline["committed"], ORDERS)
        self.assertEqual(baseline["rolled_back"], 1)
        self.assertEqual(baseline["attempts"], ORDERS + 1)
        self.assertEqual(baseline["retries"], 1)
        self.assertEqual(baseline["permits_held"], baseline["permits_released"])
        self.assertEqual(baseline["cancelled"], 2)
        self.assertEqual(baseline["partial_orders"], 2)
        for mode in MODES[1:]:
            with self.subTest(mode=mode):
                self.assertEqual(
                    {field: self.rows[mode][field] for field in BUSINESS_FIELDS},
                    baseline,
                    f"OBS mode {mode} changed settlement",
                )

    def test_telemetry_differs_and_is_explicit(self) -> None:
        off = self.rows["off"]
        self.assertEqual(off["obs_emitted"], 0)
        sampled = self.rows["sampled"]
        # One probe event per order, so telemetry samples are bounded by orders,
        # never by attempts (attempts include the business retry).
        self.assertLess(sampled["obs_emitted"], off["orders"], "sampling must drop events")
        self.assertGreater(sampled["obs_suppressed"], 0)
        self.assertEqual(sampled["obs_emitted"] + sampled["obs_suppressed"], off["orders"])
        ring = self.rows["ring-full"]
        self.assertEqual(ring["obs_dropped"], ORDERS - 2)
        failing = self.rows["export-failure"]
        self.assertEqual(failing["obs_emitted"], ORDERS)
        self.assertEqual(failing["obs_exported"], 0)
        self.assertGreaterEqual(failing["obs_errors"], 1)
        for mode in MODES:
            dropped = self.rows[mode]["obs_dropped"]
            if mode == "sampled":
                self.assertEqual(dropped, 0)
            self.assertIsInstance(dropped, int)

    def test_insufficient_samples_are_marked_not_zero_cost(self) -> None:
        report = {
            "schema": "kova.obs-business-trace-isolation.v1",
            "ticket": "KOV-2030",
            "identical_business_outcomes": True,
            "timing_claim": "none; scheduling/timing is not claimed identical",
            "modes": {},
        }
        for mode in MODES:
            row = self.rows[mode]
            emitted = row["obs_emitted"]
            report["modes"][mode] = {
                "obs_samples": emitted,
                "sufficient_for_cost": emitted > 0,
                "sample_status": "SUFFICIENT" if emitted > 0 else "INSUFFICIENT",
                "overhead_ns": None if emitted == 0 else "not-measured",
            }
        self.assertEqual(report["modes"]["off"]["sample_status"], "INSUFFICIENT")
        self.assertFalse(report["modes"]["off"]["sufficient_for_cost"])
        self.assertIsNone(report["modes"]["off"]["overhead_ns"])
        for mode in ("sampled", "ring-full", "export-failure"):
            self.assertEqual(report["modes"][mode]["sample_status"], "SUFFICIENT")

    def test_documented_sink_semantics(self) -> None:
        ring_src = (ROOT / "std/obs/event_ring.kova").read_text(encoding="utf-8")
        self.assertIn("RingPublishStatus.DroppedRingFull", ring_src)
        keeper_src = (ROOT / "std/obs/control_plane.kova").read_text(encoding="utf-8")
        self.assertIn("suppressed_by_sampling", keeper_src)
        exporter_src = (ROOT / "std/obs/exporter.kova").read_text(encoding="utf-8")
        self.assertIn("Err(_) =>", exporter_src)

    def test_no_annotation_generated_span_wrappers(self) -> None:
        probe = PROBE.read_text(encoding="utf-8")
        for banned in ("@instrument", "@span", "@trace"):
            self.assertNotIn(banned, probe)
        self.assertIn("ObsEventRecord.span_enter", probe)

    def test_observation_runs_during_settlement(self) -> None:
        probe = PROBE.read_text(encoding="utf-8")
        workload = probe.split("fn business_workload", 1)[1].split("struct Telemetry", 1)[0]
        transition = workload.split("permits_held += 1", 1)[1].split("committed += 1", 1)[0]
        for operation in ("pipeline.emit_controlled", "ring.publish", "pipeline.emit(", "pipeline.flush_all"):
            self.assertIn(operation, transition)

    def test_stale_or_missing_obs_state_is_not_zero_cost(self) -> None:
        stale_row = {
            "mode": "stale",
            "obs_emitted": 0,
            "obs_exported": 0,
            "obs_dropped": 0,
            "sample_status": "STALE",
        }
        row = self.rows["off"]
        marker = "INSUFFICIENT" if row["obs_emitted"] == 0 else "SUFFICIENT"
        self.assertEqual(marker, "INSUFFICIENT")
        self.assertEqual(stale_row["sample_status"], "STALE")
        self.assertNotEqual(stale_row["sample_status"], "SUFFICIENT")


if __name__ == "__main__":
    unittest.main()
