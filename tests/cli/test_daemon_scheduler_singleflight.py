"""Integration coverage for daemon scheduler admission and package singleflight."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def clean_env(cache: Path, socket_path: Path, **extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_DAEMON="1",
        KOVA_DAEMON_STRICT="1",
        KOVA_DAEMON_SOCK=str(socket_path),
    )
    env.update(extra)
    return env


@unittest.skipUnless(os.name != "nt", "daemon integration requires Unix sockets")
class DaemonSchedulerSingleflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="daemon-sched-sf-", dir="/tmp")
        self.root = Path(self.tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.socket = self.root / "daemon.sock"

    def tearDown(self):
        subprocess.run([KOVA, "daemon", "stop", "--socket", str(self.socket)], env=clean_env(self.cache, self.socket),
                       capture_output=True, timeout=10)
        self.tmp.cleanup()

    def project(self, name: str, *, broken: bool = False) -> Path:
        project = self.root / name
        source = project / "src"
        source.mkdir(parents=True)
        (project / "mod.kova").write_text('Mod { name: "shared_graph", paths: ["src"] }\n')
        helper = "package helper\npub fn value() -> i64 { return 7 }\n"
        main = (
            "package app\nimport helper.{value}\n@test\nfn graph_test() { assert(value() == 7) }\n"
            "fn main() -> i64 { return value() }\n"
            if not broken else
            "package app\nimport helper.{value}\nfn broken( { return value() }\n"
        )
        (source / "helper.kova").write_text(helper)
        (source / "main.kova").write_text(main)
        return project

    def run_check(self, project: Path, *flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([KOVA, "check", str(project), *flags], cwd=project, env=clean_env(self.cache, self.socket),
                              text=True, capture_output=True, timeout=120)

    def status(self) -> dict:
        result = subprocess.run([KOVA, "daemon", "status", "--socket", str(self.socket), "--json"],
                                env=clean_env(self.cache, self.socket), text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_identical_graphs_coalesce_and_failed_diagnostics_are_rewritten_or_local(self):
        first = self.project("worktree-a")
        second = self.project("worktree-b")
        first_result = self.run_check(first)
        self.assertEqual(first_result.returncode, 0, first_result.stdout + first_result.stderr)

        # Stop the primed worker so both requests remain in flight together.
        # The key must be independent of the absolute worktree prefix.
        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        processes = [subprocess.Popen([KOVA, "check", str(project)], cwd=project,
                                      env=clean_env(self.cache, self.socket), text=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for project in (first, second)]
        time.sleep(0.2)
        os.kill(worker_pid, signal.SIGCONT)
        results = [process.communicate(timeout=120) for process in processes]
        result_codes = [process.returncode for process in processes]
        self.assertTrue(all(code == 0 for code in result_codes), results)
        self.assertGreaterEqual(self.status()["singleflight_hits"], 1)
        self.assertGreaterEqual(self.status()["singleflight_coalesced_pkgs"], 1)

        bad_a = self.project("bad-a", broken=True)
        bad_b = self.project("bad-b", broken=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            bad_results = list(pool.map(self.run_check, (bad_a, bad_b)))
        self.assertTrue(all(result.returncode != 0 for result in bad_results), bad_results)
        self.assertNotIn(str(bad_a), bad_results[1].stdout + bad_results[1].stderr)

    def test_flags_and_graph_content_produce_distinct_misses(self):
        project = self.project("flags")
        plain = self.run_check(project)
        tested = self.run_check(project, "--json")
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)
        self.assertEqual(tested.returncode, 0, tested.stdout + tested.stderr)
        before = self.status()["singleflight_misses"]
        changed = self.project("changed")
        (changed / "src" / "helper.kova").write_text("package helper\npub fn value() -> i64 { return 8 }\n")
        result = self.run_check(changed)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreaterEqual(self.status()["singleflight_misses"], before + 1)

    def test_heavy_slots_are_bounded_and_checks_remain_admissible(self):
        env_extra = {"KOVA_DAEMON_HEAVY_SLOTS": "1", "KOVA_DAEMON_MAX_RSS_MB": "4096"}
        env = clean_env(self.cache, self.socket, **env_extra)
        subprocess.run([KOVA, "daemon", "start", "--socket", str(self.socket), "--idle-secs", "60"],
                       env=env, check=True, capture_output=True, timeout=30)
        projects = [self.project("build-a"), self.project("build-b")]

        def build(project: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run([KOVA, "build", str(project), "-o", str(project / "app")], cwd=project,
                                  env=env, text=True, capture_output=True, timeout=180)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(build, project) for project in projects]
            deadline = time.monotonic() + 30
            observed_active = False
            while time.monotonic() < deadline:
                scheduler = self.status()
                observed_active = observed_active or scheduler["heavy_active"] >= 1
                if observed_active:
                    break
                time.sleep(0.1)
            check = subprocess.run([KOVA, "check", str(projects[0])], cwd=projects[0], env=env,
                                   text=True, capture_output=True, timeout=120)
            builds = [future.result(timeout=180) for future in futures]
        self.assertTrue(observed_active, self.status())
        self.assertTrue(all(result.returncode == 0 for result in builds), builds)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        scheduler = self.status()
        self.assertEqual(scheduler["heavy_limit"], 1)
        self.assertLessEqual(scheduler["heavy_active"], 1)
        self.assertIn("rss_throttled", scheduler)


    def test_leader_disconnect_preserves_follower_diagnostics_and_exit_code(self):
        primed = self.project("prime-f4-leader")
        self.assertEqual(self.run_check(primed).returncode, 0)
        bad_a = self.project("f4-bad-a", broken=True)
        bad_b = self.project("f4-bad-b", broken=True)

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.25)
            leader.kill()
            leader.wait(timeout=10)
            leader.stdout.close()
            leader.stderr.close()
        finally:
            os.kill(worker_pid, signal.SIGCONT)

        f_out, f_err = follower.communicate(timeout=120)
        self.assertNotEqual(follower.returncode, 0, f"follower should fail on broken project: {f_out}{f_err}")
        self.assertTrue(len((f_out + f_err).strip()) > 0, "follower lost diagnostics after leader disconnect")

    def test_stalled_leader_timeout_preserves_follower_diagnostics_and_exit_code(self):
        primed = self.project("prime-f4-stalled-leader")
        self.assertEqual(self.run_check(primed).returncode, 0)

        def make_noisy_broken_project(name: str) -> Path:
            project = self.root / name
            source = project / "src"
            source.mkdir(parents=True)
            (project / "mod.kova").write_text('Mod { name: "shared_graph", paths: ["src"] }\n')
            (source / "helper.kova").write_text("package helper\npub fn value() -> i64 { return 7 }\n")
            # Emit many diagnostics (> 512 KiB) so a SIGSTOP'd leader fills its UDS send buffer
            # and trips the 500ms leader write deadline without closing the socket.
            bad_lines = "\n".join(f"    let _v{i}: i64 = missing_symbol_{i}()" for i in range(4000))
            (source / "main.kova").write_text(
                f"package app\nimport helper.{{value}}\nfn main() -> i64 {{\n{bad_lines}\n    return value()\n}}\n"
            )
            return project

        bad_a = make_noisy_broken_project("f4-stalled-a")
        bad_b = make_noisy_broken_project("f4-stalled-b")

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        leader = None
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.25)
            # Pause leader without killing it so the daemon hits the 500ms write timeout on leader.
            os.kill(leader.pid, signal.SIGSTOP)
        finally:
            os.kill(worker_pid, signal.SIGCONT)

        try:
            f_out, f_err = follower.communicate(timeout=120)
            combined = f_out + f_err
            self.assertNotEqual(follower.returncode, 0, f"follower should fail on broken project: {combined[:400]}")
            self.assertIn("missing_symbol_0", combined, "follower lost early diagnostics after leader timeout")
            self.assertIn("missing_symbol_", combined, "follower lost diagnostics after leader timeout")
            self.assertNotIn(str(bad_a), combined, "follower diagnostics leaked leader workspace path")
        finally:
            if leader is not None:
                try:
                    os.kill(leader.pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                leader.kill()
                leader.wait(timeout=10)
                if leader.stdout:
                    leader.stdout.close()
                if leader.stderr:
                    leader.stderr.close()

    def test_follower_disconnect_does_not_corrupt_reused_fd(self):
        primed = self.project("prime-f4-follower")
        self.assertEqual(self.run_check(primed).returncode, 0)
        bad_a = self.project("f4-fd-bad-a", broken=True)
        bad_b = self.project("f4-fd-bad-b", broken=True)
        good = self.project("f4-fd-good", broken=False)

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.2)
            follower.kill()
            follower.wait(timeout=10)
            follower.stdout.close()
            follower.stderr.close()
            # Connect a fresh client right after follower disconnect to exercise FD reuse.
            fresh = subprocess.Popen(
                [KOVA, "check", str(good)], cwd=good,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
        finally:
            os.kill(worker_pid, signal.SIGCONT)

        l_out, l_err = leader.communicate(timeout=120)
        g_out, g_err = fresh.communicate(timeout=120)
        self.assertNotEqual(leader.returncode, 0, l_out + l_err)
        self.assertEqual(fresh.returncode, 0, f"fresh client corrupted by stale FD: {g_out} {g_err}")
        self.assertNotIn("broken", g_out + g_err)

    def test_all_clients_disconnect_reaps_orphan_worker(self):
        primed = self.project("prime-f4-orphan")
        self.assertEqual(self.run_check(primed).returncode, 0)
        bad_a = self.project("f4-orphan-a", broken=True)
        bad_b = self.project("f4-orphan-b", broken=True)

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.2)
            leader.kill()
            follower.kill()
            leader.wait(timeout=10)
            follower.wait(timeout=10)
            for proc in (leader, follower):
                proc.stdout.close()
                proc.stderr.close()
        finally:
            os.kill(worker_pid, signal.SIGCONT)

        # Daemon must remain healthy and serve subsequent checks cleanly.
        after = self.run_check(primed)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        st = self.status()
        self.assertEqual(st["queued"], 0, st)

    def test_stalled_follower_then_leader_disconnect_does_not_leak_job_slot(self):
        primed = self.project("prime-f4-orphan-follower")
        self.assertEqual(self.run_check(primed).returncode, 0)

        def make_noisy_broken_project(name: str) -> Path:
            project = self.root / name
            source = project / "src"
            source.mkdir(parents=True)
            (project / "mod.kova").write_text('Mod { name: "shared_graph", paths: ["src"] }\n')
            (source / "helper.kova").write_text("package helper\npub fn value() -> i64 { return 7 }\n")
            bad_lines = "\n".join(f"    let _v{i}: i64 = missing_symbol_{i}()" for i in range(4000))
            (source / "main.kova").write_text(
                f"package app\nimport helper.{{value}}\nfn main() -> i64 {{\n{bad_lines}\n    return value()\n}}\n"
            )
            return project

        bad_a = make_noisy_broken_project("f4-stalled-follower-a")
        bad_b = make_noisy_broken_project("f4-stalled-follower-b")

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        leader = None
        follower = None
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.25)
            # Pause follower so its UDS buffer fills and scheduler_stream marks follower.client = -1.
            os.kill(follower.pid, signal.SIGSTOP)
        finally:
            os.kill(worker_pid, signal.SIGCONT)

        try:
            # Drain leader stderr until enough time has passed for the 500ms follower write timeout,
            # then kill the leader before the worker finishes so scheduler_service cancels the leader.
            deadline = time.monotonic() + 10.0
            got_bytes = 0
            t0 = time.monotonic()
            while time.monotonic() < deadline:
                chunk = leader.stderr.read(4096)
                if not chunk:
                    break
                got_bytes += len(chunk)
                if time.monotonic() - t0 >= 0.7 and got_bytes > 0:
                    break
            leader.kill()
            leader.wait(timeout=10)
            leader.stdout.close()
            leader.stderr.close()
        finally:
            if follower is not None:
                try:
                    os.kill(follower.pid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
                follower.kill()
                follower.wait(timeout=10)
                if follower.stdout:
                    follower.stdout.close()
                if follower.stderr:
                    follower.stderr.close()

        # After leader cancellation, both leader and dead follower must be cleaned up (queued == 0).
        after = self.run_check(primed)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        st = self.status()
        self.assertEqual(st["queued"], 0, f"orphaned follower leaked pool.jobs slot: {st}")

    def test_leader_then_last_follower_disconnect_cancels_clientless_worker(self):
        primed = self.project("prime-f4-clientless")
        self.assertEqual(self.run_check(primed).returncode, 0)
        bad_a = self.project("f4-clientless-a", broken=True)
        bad_b = self.project("f4-clientless-b", broken=True)

        worker_pid = self.status()["workers"][0]["pid"]
        os.kill(worker_pid, signal.SIGSTOP)
        try:
            leader = subprocess.Popen(
                [KOVA, "check", str(bad_a)], cwd=bad_a,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.15)
            follower = subprocess.Popen(
                [KOVA, "check", str(bad_b)], cwd=bad_b,
                env=clean_env(self.cache, self.socket), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            time.sleep(0.2)
            # First disconnect leader (worker must remain alive for active follower).
            leader.kill()
            leader.wait(timeout=10)
            leader.stdout.close()
            leader.stderr.close()
            time.sleep(0.15)
            # Then disconnect the last active follower while worker is still paused.
            follower.kill()
            follower.wait(timeout=10)
            follower.stdout.close()
            follower.stderr.close()
            # Daemon should cancel/reap the now-clientless leader+worker without waiting for output.
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st = self.status()
                if st["tokens_in_use"] == 0 and st["queued"] == 0:
                    break
                time.sleep(0.05)
            st = self.status()
            self.assertEqual(st["tokens_in_use"], 0, f"clientless worker not cancelled: {st}")
            self.assertEqual(st["queued"], 0, f"clientless leader job not released: {st}")
        finally:
            try:
                os.kill(worker_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass

        after = self.run_check(primed)
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)

if __name__ == "__main__":
    unittest.main()
