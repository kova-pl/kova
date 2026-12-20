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


if __name__ == "__main__":
    unittest.main()
