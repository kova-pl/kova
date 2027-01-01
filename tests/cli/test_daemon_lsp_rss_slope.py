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


def theil_sen_slope(samples: Sequence[float], rounds: Sequence[int] | None = None) -> float:
    """Compute the Theil-Sen estimator (median pairwise slope) per round."""
    n = len(samples)
    if n < 2:
        return 0.0
    xs = list(range(n)) if rounds is None else [int(x) for x in rounds]
    if len(xs) != n:
        raise ValueError(f"rounds length ({len(xs)}) must match samples length ({n})")
    slopes: list[float] = []
    for i in range(n):
        xi = xs[i]
        yi = float(samples[i])
        for j in range(i + 1, n):
            dx = xs[j] - xi
            if dx == 0:
                continue
            slopes.append((float(samples[j]) - yi) / float(dx))
    if not slopes:
        return 0.0
    return float(statistics.median(slopes))


def evaluate_rss_retention(
    samples_mib: Sequence[float],
    *,
    rounds: Sequence[int] | None = None,
    max_slope_mib_per_round: float = MAX_SLOPE_MIB_PER_ROUND,
    max_median_delta_mib: float = MAX_MEDIAN_DELTA_MIB,
    window: int = 10,
) -> tuple[bool, dict[str, float]]:
    """Evaluate persistent-process RSS retention against Gate B thresholds."""
    if len(samples_mib) < max(2, window):
        raise ValueError(f"need at least {max(2, window)} RSS samples, got {len(samples_mib)}")
    slope = theil_sen_slope(samples_mib, rounds=rounds)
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
        KOVA_DAEMON="1",
        KOVA_DAEMON_STRICT="1",
        KOVA_DAEMON_SOCK=str(sock_path),
        KOVA_DAEMON_IDLE_DEHYDRATE_SEC="1",
    )
    return env


def _sample_daemon_worker_rss_mib(status_info: dict[str, object]) -> tuple[float, list[int]]:
    """Return aggregate worker RSS (MiB) and active worker PIDs from daemon status JSON."""
    workers = status_info.get("workers")
    if not isinstance(workers, list):
        return 0.0, []
    total_mib = 0.0
    pids: list[int] = []
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        wpid = worker.get("pid")
        if isinstance(wpid, int) and wpid > 0:
            pids.append(wpid)
            try:
                total_mib += read_process_rss_mib(wpid)
                continue
            except Exception:
                pass
        rss_bytes = worker.get("rss_bytes")
        if isinstance(rss_bytes, (int, float)) and rss_bytes > 0:
            total_mib += float(rss_bytes) / (1024.0 * 1024.0)
    return total_mib, pids


def validate_worker_rss_retention(
    worker_samples: Sequence[tuple[int, float]],
    observed_worker_pids: set[int],
    *,
    measured_rounds: int,
    max_slope_mib_per_round: float = MAX_SLOPE_MIB_PER_ROUND,
    max_median_delta_mib: float = MAX_MEDIAN_DELTA_MIB,
    window: int = 10,
) -> tuple[bool, dict[str, float]]:
    """Require real worker PID/RSS telemetry before evaluating Gate B worker retention."""
    if not observed_worker_pids:
        raise AssertionError("Gate B worker telemetry missing: no worker PIDs observed in daemon status")
    min_samples = max(2, window, measured_rounds // 2)
    if len(worker_samples) < min_samples:
        raise AssertionError(
            f"Gate B worker telemetry insufficient: got {len(worker_samples)} successful RSS samples "
            f"(required >= {min_samples} across {measured_rounds} measured rounds; pids={sorted(observed_worker_pids)})"
        )
    rounds = [round_idx for round_idx, _ in worker_samples]
    samples_mib = [rss_mib for _, rss_mib in worker_samples]
    return evaluate_rss_retention(
        samples_mib,
        rounds=rounds,
        max_slope_mib_per_round=max_slope_mib_per_round,
        max_median_delta_mib=max_median_delta_mib,
        window=window,
    )


class RssRetentionStatisticsTests(unittest.TestCase):
    """Pure-Python unit tests verifying Gate B statistical checks."""

    def test_flat_noisy_series_passes(self) -> None:
        samples = [128.0 + ((i * 7) % 5) * 0.25 for i in range(100)]
        ok, metrics = evaluate_rss_retention(samples)
        self.assertTrue(ok, metrics)
        self.assertLessEqual(metrics["slope_mib_per_round"], MAX_SLOPE_MIB_PER_ROUND)
        self.assertLessEqual(metrics["median_delta_mib"], MAX_MEDIAN_DELTA_MIB)

    def test_missing_worker_telemetry_fails_explicitly(self) -> None:
        self.assertEqual(_sample_daemon_worker_rss_mib({}), (0.0, []))
        self.assertEqual(_sample_daemon_worker_rss_mib({"workers": []}), (0.0, []))
        with self.assertRaisesRegex(AssertionError, "no worker PIDs observed"):
            validate_worker_rss_retention([], set(), measured_rounds=100)
        with self.assertRaisesRegex(AssertionError, "worker telemetry insufficient"):
            validate_worker_rss_retention([(i, 32.0) for i in range(10)], {1234}, measured_rounds=100)
        ok, metrics = validate_worker_rss_retention([(i, 32.0) for i in range(60)], {1234}, measured_rounds=100)
        self.assertTrue(ok, metrics)

    def test_sparse_worker_rounds_compute_true_per_round_slope(self) -> None:
        # Even rounds only (every other round dropped): true trend is 0.3 MiB/round,
        # which would falsely look like 0.6 MiB/sample (> 0.5) if round indices were ignored.
        sparse = [(r, 100.0 + 0.3 * r) for r in range(0, 100, 2)]
        ok, metrics = validate_worker_rss_retention(sparse, {4321}, measured_rounds=100)
        self.assertTrue(ok, metrics)
        self.assertAlmostEqual(metrics["slope_mib_per_round"], 0.3, places=6)
        self.assertLess(metrics["slope_mib_per_round"], MAX_SLOPE_MIB_PER_ROUND)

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

    def _write_query_project(self, proj: Path, seq: int) -> Path:
        proj.mkdir(parents=True, exist_ok=True)
        entry = proj / "query_probe.kova"
        entry.write_text(
            f"""package query_probe

pub fn compute(x: i64) -> i64 {{
    return x + {seq}
}}

pub fn main() -> i64 {{
    return compute({seq % 17})
}}
""",
            encoding="utf-8",
        )
        return entry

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
        qproj_a = self.root / "qproj_a"
        qproj_b = self.root / "qproj_b"
        self._write_project(proj_a, 0)
        self._write_project(proj_b, 0)
        self._write_query_project(qproj_a, 0)
        self._write_query_project(qproj_b, 0)

        coord_samples_mib: list[float] = []
        worker_samples: list[tuple[int, float]] = []
        seen_worker_pids: set[int] = set()
        max_dehydrate_events = 0
        total_rounds = WARMUP_ROUNDS + MEASURED_ROUNDS

        def _query_status() -> dict[str, object]:
            st = subprocess.run(
                [str(KOVA), "daemon", "status", "--socket", str(self.sock), "--json"],
                cwd=self.root,
                env=self.env,
                text=True,
                capture_output=True,
                timeout=10,
                check=True,
            )
            return json.loads(st.stdout)

        for r in range(total_rounds):
            target_proj = proj_a if (r % 2 == 0) else proj_b
            target_qproj = qproj_a if (r % 2 == 0) else qproj_b
            self._write_project(target_proj, r + 1)
            query_file = self._write_query_project(target_qproj, r + 1)

            # Drive strict daemon check (worker processes) + @comptime_check.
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

            # Drive coordinator QueryDb directly via query-check so workspace
            # hydration/dehydration is exercised and measured.
            qres = subprocess.run(
                [str(KOVA), "daemon", "query-check", str(query_file), "--socket", str(self.sock), "--json"],
                cwd=self.root,
                env=self.env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                qres.returncode,
                0,
                f"daemon query-check failed on round {r}:\nstdout={qres.stdout}\nstderr={qres.stderr}",
            )

            # Periodically pause past KOVA_DAEMON_IDLE_DEHYDRATE_SEC=1 so idle
            # workspaces exercise dehydration & rehydration.
            if (r + 1) % 25 == 0:
                deadline = time.monotonic() + 3.0
                time.sleep(1.15)
                while time.monotonic() < deadline:
                    st_poll = _query_status()
                    ev = int(st_poll.get("dehydrate_events", 0) or 0)
                    if ev > max_dehydrate_events:
                        max_dehydrate_events = ev
                        break
                    time.sleep(0.25)

            status_info = _query_status()
            dehydrate_events = int(status_info.get("dehydrate_events", 0) or 0)
            if dehydrate_events > max_dehydrate_events:
                max_dehydrate_events = dehydrate_events

            worker_rss_mib, wpids = _sample_daemon_worker_rss_mib(status_info)
            seen_worker_pids.update(wpids)

            if r >= WARMUP_ROUNDS:
                coord_samples_mib.append(read_process_rss_mib(daemon_pid))
                if wpids and worker_rss_mib > 0.0:
                    worker_samples.append((r - WARMUP_ROUNDS, worker_rss_mib))

        self.assertGreaterEqual(
            max_dehydrate_events,
            1,
            "expected at least one QueryDb workspace dehydration event after idle pause",
        )

        ok, metrics = evaluate_rss_retention(coord_samples_mib)
        self.assertTrue(
            ok,
            f"Gate B daemon coordinator RSS retention failed: {metrics} "
            f"(limits: slope <= {MAX_SLOPE_MIB_PER_ROUND} MiB/round, "
            f"median_delta <= {MAX_MEDIAN_DELTA_MIB} MiB)",
        )

        worker_ok, worker_metrics = validate_worker_rss_retention(
            worker_samples,
            seen_worker_pids,
            measured_rounds=MEASURED_ROUNDS,
        )
        self.assertTrue(
            worker_ok,
            f"Gate B daemon worker RSS retention failed (pids={sorted(seen_worker_pids)}): "
            f"{worker_metrics} (limits: slope <= {MAX_SLOPE_MIB_PER_ROUND} MiB/round, "
            f"median_delta <= {MAX_MEDIAN_DELTA_MIB} MiB)",
        )


if __name__ == "__main__":
    unittest.main()
