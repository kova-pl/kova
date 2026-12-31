"""Gate B: Persistent-process RSS retention & Theil-Sen slope regression test.

Runs a persistent `kova daemon` through 20 warmup rounds + 100 measured rounds
of `check` (including `@comptime_check`), daemon `query`, and periodic workspace
dehydration (`KOVA_DAEMON_IDLE_DEHYDRATE_SEC`), sampling resident memory (RSS)
after each measured round.

Fails if:
  - Theil-Sen median pairwise RSS slope > 0.5 MiB/round, OR
  - median(final 10 rounds) - median(first 10 rounds) > 64.0 MiB.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time
import unittest
from typing import Sequence

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()

WARMUP_ROUNDS = int(os.environ.get("KOVA_RSS_GATE_WARMUP_ROUNDS", "20"))
MEASURED_ROUNDS = int(os.environ.get("KOVA_RSS_GATE_MEASURED_ROUNDS", "100"))
MAX_SLOPE_MIB_PER_ROUND = 0.5
MAX_MEDIAN_DELTA_MIB = 64.0


def theil_sen_slope(samples: Sequence[float]) -> float:
    """Compute the Theil-Sen estimator (median pairwise slope) for evenly spaced samples."""
    n = len(samples)
    if n < 2:
        return 0.0
    slopes: list[float] = []
    for i in range(n):
        yi = float(samples[i])
        for j in range(i + 1, n):
            slopes.append((float(samples[j]) - yi) / float(j - i))
    return float(statistics.median(slopes))


def evaluate_rss_retention(
    samples_mib: Sequence[float],
    *,
    max_slope_mib_per_round: float = MAX_SLOPE_MIB_PER_ROUND,
    max_median_delta_mib: float = MAX_MEDIAN_DELTA_MIB,
    window: int = 10,
) -> tuple[bool, dict[str, float]]:
    """Evaluate persistent-process RSS retention against Gate B thresholds."""
    if len(samples_mib) < max(2, window):
        raise ValueError(f"need at least {max(2, window)} RSS samples, got {len(samples_mib)}")
    slope = theil_sen_slope(samples_mib)
    first_med = float(statistics.median(samples_mib[:window]))
    last_med = float(statistics.median(samples_mib[-window:]))
    delta = last_med - first_med
    ok = (slope <= max_slope_mib_per_round) and (delta <= max_median_delta_mib)
    metrics = {
        "slope_mib_per_round": slope,
        "first_window_median_mib": first_med,
        "last_window_median_mib": last_med,
        "median_delta_mib": delta,
        "min_mib": float(min(samples_mib)),
        "max_mib": float(max(samples_mib)),
    }
    return ok, metrics


def read_process_rss_mib(pid: int) -> float:
    """Read current resident set size (MiB) for `pid` on Linux/POSIX."""
    status_path = Path(f"/proc/{pid}/status")
    if status_path.is_file():
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) / 1024.0
    out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True, timeout=5)
    kb = int(out.strip())
    return kb / 1024.0


def _daemon_env(cache_dir: Path, sock_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_DAEMON_SOCKET=str(sock_path),
        KOVA_DAEMON_IDLE_DEHYDRATE_SEC="1",
    )
    return env


class RssRetentionStatisticsTests(unittest.TestCase):
    """Pure-Python unit tests verifying Gate B statistical checks."""

    def test_flat_noisy_series_passes(self) -> None:
        samples = [128.0 + ((i * 7) % 5) * 0.25 for i in range(100)]
        ok, metrics = evaluate_rss_retention(samples)
        self.assertTrue(ok, metrics)
        self.assertLessEqual(metrics["slope_mib_per_round"], MAX_SLOPE_MIB_PER_ROUND)
        self.assertLessEqual(metrics["median_delta_mib"], MAX_MEDIAN_DELTA_MIB)

    def test_linear_leak_exceeding_slope_fails(self) -> None:
        samples = [100.0 + 0.65 * i for i in range(100)]
        ok, metrics = evaluate_rss_retention(samples)
        self.assertFalse(ok, metrics)
        self.assertGreater(metrics["slope_mib_per_round"], MAX_SLOPE_MIB_PER_ROUND)

    def test_step_jump_exceeding_median_delta_fails(self) -> None:
        samples = [100.0] * 50 + [180.0] * 50
        ok, metrics = evaluate_rss_retention(samples)
        self.assertFalse(ok, metrics)
        self.assertGreater(metrics["median_delta_mib"], MAX_MEDIAN_DELTA_MIB)


@unittest.skipIf(os.name == "nt", "AF_UNIX daemon requires POSIX host")
@unittest.skipUnless(KOVA.is_file(), f"Set KOVA_BIN to a built Stage-1 compiler ({KOVA})")
class DaemonLspRssSlopeTests(unittest.TestCase):
    """Persistent daemon RSS retention test (20 warmup + 100 measured rounds)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="krss-", dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.sock = self.root / "d.sock"
        self.env = _daemon_env(self.cache, self.sock)
        self.addCleanup(self._stop_daemon)

    def _stop_daemon(self) -> None:
        if self.sock.exists():
            try:
                subprocess.run(
                    [str(KOVA), "daemon", "stop", "--socket", str(self.sock)],
                    cwd=self.root,
                    env=self.env,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
            except Exception:
                pass

    def _write_project(self, proj: Path, seq: int) -> Path:
        src = proj / "src"
        src.mkdir(parents=True, exist_ok=True)
        (proj / "mod.kova").write_text(
            'Mod { name: "rss_probe", paths: ["src"] }\n',
            encoding="utf-8",
        )
        main_file = src / "main.kova"
        main_file.write_text(
            f"""package rss_probe

import std.meta.analysis.{{AnalysisCtx}}

@annotation(targets: [.fn])
pub struct audited {{}}

@comptime_check(id: "rss_probe.audit", on: ["audited"])
@pure
@no_io
pub fn check_audited(ctx: AnalysisCtx) -> void {{
    let items = ctx.items_with_attr("audited")
    let _ = items.len()
}}

@audited
pub fn compute(x: i64) -> i64 {{
    return x + {seq}
}}

pub fn main() -> i64 {{
    return compute({seq % 17})
}}
""",
            encoding="utf-8",
        )
        return main_file

    def test_persistent_daemon_rss_slope_and_delta(self) -> None:
        start = subprocess.run(
            [str(KOVA), "daemon", "start", "--socket", str(self.sock), "--idle-secs", "120", "--json"],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
        start_info = json.loads(start.stdout)
        daemon_pid = int(start_info["pid"])

        proj_a = self.root / "proj_a"
        proj_b = self.root / "proj_b"
        self._write_project(proj_a, 0)
        self._write_project(proj_b, 0)

        samples_mib: list[float] = []
        total_rounds = WARMUP_ROUNDS + MEASURED_ROUNDS

        for r in range(total_rounds):
            target_proj = proj_a if (r % 2 == 0) else proj_b
            self._write_project(target_proj, r + 1)

            # Drive daemon check + @comptime_check + query path.
            res = subprocess.run(
                [str(KOVA), "check", "--daemon", str(target_proj)],
                cwd=self.root,
                env=self.env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"daemon check failed on round {r}:\nstdout={res.stdout}\nstderr={res.stderr}",
            )

            # Periodically pause past KOVA_DAEMON_IDLE_DEHYDRATE_SEC=1 so idle
            # workspaces exercise dehydration & rehydration.
            if (r + 1) % 25 == 0:
                time.sleep(1.15)
                subprocess.run(
                    [str(KOVA), "daemon", "status", "--socket", str(self.sock), "--json"],
                    cwd=self.root,
                    env=self.env,
                    capture_output=True,
                    timeout=10,
                    check=True,
                )

            if r >= WARMUP_ROUNDS:
                samples_mib.append(read_process_rss_mib(daemon_pid))

        ok, metrics = evaluate_rss_retention(samples_mib)
        self.assertTrue(
            ok,
            f"Gate B persistent daemon RSS retention failed: {metrics} "
            f"(limits: slope <= {MAX_SLOPE_MIB_PER_ROUND} MiB/round, "
            f"median_delta <= {MAX_MEDIAN_DELTA_MIB} MiB)",
        )


if __name__ == "__main__":
    unittest.main()
