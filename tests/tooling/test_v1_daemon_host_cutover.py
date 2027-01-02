"""End-to-end integration tests for Track V1: Compiler v2 Host & Mem cutover into live `kova daemon`."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return Path(env_bin).resolve()
    exe = "kova.exe" if os.name == "nt" else "kova"
    for candidate in (ROOT / "build" / exe, ROOT / "build" / "Release" / exe):
        if candidate.is_file():
            return candidate.resolve()
    return (ROOT / "build" / exe).resolve()


KOVA = _resolve_kova_bin()


def _clean_env(cache: Path, socket_path: Path, **extra: str) -> dict[str, str]:
    keep = ("PATH", "HOME", "USER", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC", "SDKROOT", "DEVELOPER_DIR", "CC", "CXX")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KOVA_SOURCE_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_DAEMON="1",
        KOVA_DAEMON_STRICT="1",
        KOVA_DAEMON_SOCK=str(socket_path),
    )
    env.update(extra)
    return env


class TestV1DaemonHostCutoverStatic(unittest.TestCase):
    def test_v2_subsystems_wired_into_daemon_spine(self) -> None:
        sched = (ROOT / "compiler/daemon_scheduler.kova").read_text(encoding="utf-8")
        driver = (ROOT / "compiler/driver_daemon.kova").read_text(encoding="utf-8")
        worker = (ROOT / "compiler/daemon_worker.kova").read_text(encoding="utf-8")
        session = (ROOT / "compiler/daemon_session.kova").read_text(encoding="utf-8")
        proto = (ROOT / "compiler/daemon_protocol.kova").read_text(encoding="utf-8")

        self.assertIn("import stage1.v2.host.compiler_host.{", sched)
        self.assertIn("import stage1.v2.mem.ledger.{", sched)
        self.assertIn("daemon_join_flight", sched)
        self.assertIn("daemon_dispatch_job", sched)
        self.assertIn("daemon_settle_job", sched)

        self.assertIn("import stage1.v2.host.compiler_host.{CompilerHost}", driver)
        self.assertIn("import stage1.v2.mem.daemon_artifact_store.{DaemonArtifactStore", driver)
        self.assertIn("import stage1.v2.mem.ledger.{MemManager, MemoryTier", driver)
        self.assertIn("artifact_store.put_mirror_summary", driver)

        self.assertIn("import stage1.v2.mem.ledger.{MemManager, MemoryTier", worker)
        self.assertIn("T4_WorkerScratch", worker)

        self.assertIn("import stage1.v2.jit.khp2.{KHP2_REVISION}", session)
        self.assertNotIn("pub fn daemon_encode_status_response(", proto)


@unittest.skipUnless(os.name != "nt", "daemon integration requires Unix sockets")
class TestV1DaemonHostCutoverLive(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v1-hc-", dir=tempfile.gettempdir())
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.socket = self.root / "daemon.sock"

    def tearDown(self) -> None:
        try:
            subprocess.run(
                [str(KOVA), "daemon", "stop", "--socket", str(self.socket)],
                env=_clean_env(self.cache, self.socket),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        finally:
            self._tmp.cleanup()

    def _make_project(self, name: str) -> Path:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "v1_demo", paths: ["src"] }\n', encoding="utf-8")
        (src / "helper.kova").write_text(
            "package helper\npub fn answer() -> i64 { return 42 }\n", encoding="utf-8"
        )
        (src / "main.kova").write_text(
            "package app\nimport helper.{answer}\nfn main() -> i64 { return answer() }\n",
            encoding="utf-8",
        )
        return proj

    def _status(self) -> dict:
        r = subprocess.run(
            [str(KOVA), "daemon", "status", "--socket", str(self.socket), "--json"],
            env=_clean_env(self.cache, self.socket),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout)

    def _wait_idle(self, timeout_s: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout_s
        last = {}
        while time.monotonic() < deadline:
            last = self._status()
            v2h = last.get("v2_host", {})
            if (
                last.get("queued") == 0
                and last.get("tokens_in_use") == 0
                and v2h.get("active_requests") == 0
                and v2h.get("active_processes") == 0
                and v2h.get("active_flights") == 0
            ):
                return last
            time.sleep(0.1)
        return last

    def test_v2_host_mem_exec_query_and_artifact_store_lifecycle(self) -> None:
        env = _clean_env(self.cache, self.socket)
        start = subprocess.run(
            [str(KOVA), "daemon", "start", "--socket", str(self.socket), "--idle-secs", "60", "--json"],
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        st0 = json.loads(start.stdout)
        self.assertTrue(st0["running"])
        self.assertEqual(st0["khp2_revision"], 3)

        v2h0 = st0["v2_host"]
        self.assertEqual(v2h0["state"], "ready")
        self.assertTrue(v2h0["semantic_key"].startswith("sem:"), v2h0)
        self.assertTrue(v2h0["codegen_key"].startswith("cg:"), v2h0)
        self.assertEqual(v2h0["active_requests"], 0)
        self.assertEqual(v2h0["active_flights"], 0)
        self.assertEqual(v2h0["active_processes"], 0)
        self.assertGreaterEqual(v2h0["worker_slots_idle"], 2)
        self.assertEqual(v2h0["governor_memory_committed"], 0)
        self.assertEqual(v2h0["governor_workers_committed"], 0)

        v2m0 = st0["v2_mem"]
        self.assertGreater(v2m0["root_hard_bytes"], 0)
        self.assertEqual(v2m0["root_pressure"], "normal")
        self.assertGreater(v2m0["t0_used_bytes"], 0)
        self.assertEqual(v2m0["t3_used_bytes"], 0)

        # 1. Execute `kova check` via worker -> RequestScope + WorkerSlot + ProcessSupervisor + T3 settle cleanly.
        proj = self._make_project("proj-exec")
        chk = subprocess.run(
            [str(KOVA), "check", str(proj)],
            cwd=proj,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        st1 = self._wait_idle()
        v2h1 = st1["v2_host"]
        v2m1 = st1["v2_mem"]
        self.assertGreaterEqual(v2h1["completed_requests"], 1)
        self.assertGreaterEqual(v2h1["manifest_generation"], 2)
        self.assertGreaterEqual(v2h1["supervisor_completed_drains"], 1)
        self.assertEqual(v2h1["active_requests"], 0)
        self.assertEqual(v2h1["active_processes"], 0)
        self.assertEqual(v2h1["active_flights"], 0)
        self.assertEqual(v2h1["worker_slots_running"], 0)
        self.assertEqual(v2h1["governor_memory_committed"], 0)
        self.assertEqual(v2h1["governor_workers_committed"], 0)
        self.assertEqual(v2m1["t3_used_bytes"], 0)

        # 2. Execute `kova daemon query-check` -> RequestScope + T3 + ArtifactStore T2 mirror populated.
        entry = proj / "src" / "main.kova"
        qc = subprocess.run(
            [str(KOVA), "daemon", "query-check", str(entry), "--socket", str(self.socket), "--json"],
            cwd=proj,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(qc.returncode, 0, qc.stdout + qc.stderr)
        qresp = json.loads(qc.stdout)
        self.assertTrue(qresp["ok"], qresp)
        self.assertEqual(qresp["exit_code"], 0, qresp)

        st2 = self._wait_idle()
        v2h2 = st2["v2_host"]
        v2m2 = st2["v2_mem"]
        self.assertGreater(v2h2["completed_requests"], v2h1["completed_requests"])
        self.assertGreaterEqual(v2m2["artifact_store_puts"], 1)
        self.assertGreaterEqual(v2m2["artifact_store_mirror_entries"], 1)
        self.assertGreater(v2m2["artifact_store_mirror_bytes"], 0)
        self.assertGreater(v2m2["t2_used_bytes"], 0)
        self.assertEqual(v2m2["t3_used_bytes"], 0)

        # 3. Thin-client digest/socket parity (if kova-thin is built beside KOVA).
        thin = KOVA.parent / "kova-thin"
        if thin.is_file():
            thin_env = dict(env, KOVA_CORE_BIN=str(KOVA))
            thin_st_res = subprocess.run(
                [str(thin), "daemon", "status", "--socket", str(self.socket), "--json"],
                env=thin_env,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(thin_st_res.returncode, 0, thin_st_res.stdout + thin_st_res.stderr)
            thin_st = json.loads(thin_st_res.stdout)
            self.assertEqual(thin_st["compiler_digest"], st0["compiler_digest"], thin_st)
            self.assertEqual(thin_st["socket"], st0["socket"], thin_st)

    def test_follower_safe_singleflight_and_cancellation_settle_zero_leak(self) -> None:
        env = _clean_env(self.cache, self.socket)
        proj_a = self._make_project("sf-a")
        proj_b = self._make_project("sf-b")

        # Prime a worker so we can pause it to overlap leader and follower deterministically.
        prime = subprocess.run(
            [str(KOVA), "check", str(proj_a)],
            cwd=proj_a,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(prime.returncode, 0, prime.stdout + prime.stderr)
        st_prime = self._wait_idle()
        self.assertTrue(st_prime["workers"], st_prime)
        worker_pid = st_prime["workers"][0]["pid"]

        # Pause worker, wait deterministically for leader to dispatch and follower to join flight.
        os.kill(worker_pid, signal.SIGSTOP)
        leader = None
        follower = None
        coalesced = False
        try:
            leader = subprocess.Popen(
                [str(KOVA), "check", str(proj_a)],
                cwd=proj_a,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                st = self._status()
                if st.get("tokens_in_use", 0) >= 1 and st.get("v2_host", {}).get("active_requests", 0) >= 1:
                    break
                time.sleep(0.05)

            follower = subprocess.Popen(
                [str(KOVA), "check", str(proj_b)],
                cwd=proj_b,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                st = self._status()
                if st.get("singleflight_hits", 0) >= 1:
                    coalesced = True
                    break
                time.sleep(0.05)
            self.assertTrue(coalesced, self._status())

            # Kill leader while follower is attached -> FlightRegistry preserves shared flight & worker!
            leader.kill()
            leader.wait(timeout=10)
        finally:
            try:
                os.kill(worker_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
            if leader is not None:
                if leader.poll() is None:
                    leader.kill()
                    leader.wait(timeout=10)
                if leader.stdout:
                    leader.stdout.close()
                if leader.stderr:
                    leader.stderr.close()
            if not coalesced and follower is not None:
                if follower.poll() is None:
                    follower.kill()
                    follower.wait(timeout=10)
                if follower.stdout:
                    follower.stdout.close()
                if follower.stderr:
                    follower.stderr.close()

        assert follower is not None
        flw_out, flw_err = follower.communicate(timeout=120)
        self.assertEqual(follower.returncode, 0, flw_out + flw_err)

        st_after = self._wait_idle()
        self.assertGreaterEqual(st_after["singleflight_hits"], 1, st_after)
        self.assertGreaterEqual(st_after["singleflight_coalesced_pkgs"], 1, st_after)
        v2h = st_after["v2_host"]
        v2m = st_after["v2_mem"]
        self.assertEqual(v2h["active_requests"], 0, v2h)
        self.assertEqual(v2h["active_flights"], 0, v2h)
        self.assertEqual(v2h["active_processes"], 0, v2h)
        self.assertEqual(v2h["worker_slots_running"], 0, v2h)
        self.assertEqual(v2h["governor_memory_committed"], 0, v2h)
        self.assertEqual(v2h["governor_workers_committed"], 0, v2h)
        self.assertEqual(v2m["t3_used_bytes"], 0, v2m)

        # Standalone cancellation (no follower) -> ProcessSupervisor 5-step cancel + RequestScope Cancelled.
        worker_pid2 = st_after["workers"][0]["pid"]
        drains_before = v2h["supervisor_completed_drains"]
        os.kill(worker_pid2, signal.SIGSTOP)
        victim = None
        try:
            victim = subprocess.Popen(
                [str(KOVA), "check", str(proj_a)],
                cwd=proj_a,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if self._status().get("tokens_in_use", 0) >= 1:
                    break
                time.sleep(0.05)
            victim.kill()
            victim.wait(timeout=10)
        finally:
            try:
                os.kill(worker_pid2, signal.SIGCONT)
            except ProcessLookupError:
                pass
            if victim is not None:
                if victim.poll() is None:
                    victim.kill()
                    victim.wait(timeout=10)
                if victim.stdout:
                    victim.stdout.close()
                if victim.stderr:
                    victim.stderr.close()

        st_cancel = self._wait_idle()
        v2h_c = st_cancel["v2_host"]
        v2m_c = st_cancel["v2_mem"]
        self.assertGreaterEqual(v2h_c["cancelled_requests"], 1, v2h_c)
        self.assertGreater(v2h_c["supervisor_completed_drains"], drains_before, v2h_c)
        self.assertEqual(v2h_c["active_requests"], 0, v2h_c)
        self.assertEqual(v2h_c["active_processes"], 0, v2h_c)
        self.assertEqual(v2h_c["active_flights"], 0, v2h_c)
        self.assertEqual(v2h_c["governor_memory_committed"], 0, v2h_c)
        self.assertEqual(v2h_c["governor_workers_committed"], 0, v2h_c)
        self.assertEqual(v2m_c["t3_used_bytes"], 0, v2m_c)


if __name__ == "__main__":
    unittest.main(verbosity=2)
