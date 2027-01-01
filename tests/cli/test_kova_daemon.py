"""End-to-end tests and latency checks for `kova daemon` foundation."""

from itertools import permutations
import json
import os
from pathlib import Path
import signal
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import stat
import statistics
import struct
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
    )
    env.update(extra)
    return env


_digests = {}


def _uds_rpc(sock_path: Path, payload: dict) -> dict:
    if sock_path not in _digests:
        status = subprocess.check_output(
            [KOVA, "daemon", "status", "--json", "--socket", str(sock_path)], timeout=10
        )
        _digests[sock_path] = json.loads(status)["compiler_digest"].encode()
    digest = _digests[sock_path]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(30.0)
        conn.connect(str(sock_path))

        def send(kind, body):
            conn.sendall(struct.pack("<IBBH", len(body), 2, kind, 1) + body)

        def read(n):
            data = bytearray()
            while len(data) < n:
                chunk = conn.recv(n - len(data))
                if not chunk:
                    raise RuntimeError("EOF reading daemon frame")
                data.extend(chunk)
            return bytes(data)

        def receive():
            size, version, kind, stream = struct.unpack("<IBBH", read(8))
            assert (version, stream) == (2, 1)
            return kind, read(size)

        send(1, digest)
        assert receive() == (2, digest)
        send(3, json.dumps(payload).encode())
        while True:
            kind, body = receive()
            if kind == 8:
                return json.loads(body)
            assert kind in (4, 5)


@unittest.skipIf(os.name == "nt", "AF_UNIX daemon requires POSIX host")
class KovaDaemonTests(unittest.TestCase):
    def setUp(self):
        # Keep temp dir under /tmp so AF_UNIX sun_path stays well under macOS 104-byte limit.
        self._tmp = tempfile.TemporaryDirectory(prefix="kd-", dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self._sockets: list[Path] = []
        self.addCleanup(self._stop_all_daemons)

    def _stop_all_daemons(self):
        for sock in self._sockets:
            if sock.exists():
                try:
                    subprocess.run(
                        [KOVA, "daemon", "stop", "--socket", str(sock)],
                        cwd=self.root,
                        env=_clean_env(self.cache),
                        capture_output=True,
                        timeout=10,
                    )
                except Exception:
                    pass

    def _sock(self, name: str = "d.sock") -> Path:
        path = self.root / name
        self._sockets.append(path)
        return path

    def _make_project(self, name: str, main_body: str, extra_mod: str = "") -> Path:
        proj = self.root / name
        src = proj / "src"
        src.mkdir(parents=True)
        (proj / "mod.kova").write_text(f'Mod {{ name: "{name}", paths: ["src"] }}\n')
        (src / "main.kova").write_text(main_body)
        if extra_mod:
            (src / "helper.kova").write_text(extra_mod)
        return proj

    def test_lifecycle_start_status_stop_and_socket_cleanup(self):
        sock = self._sock("life.sock")
        env = _clean_env(self.cache)

        started = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        info = json.loads(started.stdout)
        self.assertTrue(info["ok"])
        self.assertTrue(info["running"])
        self.assertEqual(info["protocol_version"], 2)
        self.assertEqual(info["socket"], str(sock))
        self.assertGreater(info["pid"], 0)
        self.assertTrue(info["compiler_digest"])
        self.assertEqual(info["sessions"], [])
        self.assertTrue(sock.exists())
        self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o600)

        # Idempotent start returns the same daemon PID.
        started2 = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(started2.returncode, 0, started2.stdout + started2.stderr)
        self.assertEqual(json.loads(started2.stdout)["pid"], info["pid"])

        # Another client can occupy the reactor during the status handshake.
        # Release it after the short discovery timeout but within the RPC budget.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as pending:
            pending.connect(str(sock))
            with subprocess.Popen(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as status:
                time.sleep(0.5)
                pending.close()
                stdout, stderr = status.communicate(timeout=15)
        self.assertEqual(status.returncode, 0, stdout + stderr)
        status_obj = json.loads(stdout)
        self.assertTrue(status_obj["running"], status_obj)
        self.assertEqual(status_obj["pid"], info["pid"])
        self.assertEqual(status_obj["requests_served"], 0)

        # Stop shuts down cleanly and unlinks socket.
        stopped = subprocess.run(
            [KOVA, "daemon", "stop", "--socket", str(sock), "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertTrue(json.loads(stopped.stdout)["stopped"])
        self.assertFalse(sock.exists())

        status_after = subprocess.run(
            [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(status_after.returncode, 0)
        self.assertFalse(json.loads(status_after.stdout)["running"])

    def test_exec_check_build_run_test_success_and_errors(self):
        sock = self._sock("exec.sock")
        base_env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        daemon_env = dict(base_env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1")

        start = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=base_env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)

        proj = self._make_project(
            "app_ok",
            'fn main() -> i64 {\n    println("hello from daemon run")\n    return 7\n}\n',
        )

        # 1. check (success)
        cold_check = subprocess.run(
            [KOVA, "check", str(proj)], cwd=self.root, env=base_env, text=True, capture_output=True, timeout=60
        )
        warm_check = subprocess.run(
            [KOVA, "check", str(proj)], cwd=self.root, env=daemon_env, text=True, capture_output=True, timeout=60
        )
        self.assertEqual(warm_check.returncode, 0, warm_check.stdout + warm_check.stderr)
        self.assertEqual(warm_check.returncode, cold_check.returncode)
        self.assertEqual(warm_check.stdout, cold_check.stdout)
        self.assertEqual(warm_check.stderr, cold_check.stderr)

        # 2. check (compile error: exact stdout/stderr/exit_code match)
        bad_file = self.root / "bad.kova"
        bad_file.write_text('fn main() -> i64 { return "not_an_int" }\n')
        cold_err = subprocess.run(
            [KOVA, "check", str(bad_file)], cwd=self.root, env=base_env, text=True, capture_output=True, timeout=60
        )
        warm_err = subprocess.run(
            [KOVA, "check", str(bad_file)], cwd=self.root, env=daemon_env, text=True, capture_output=True, timeout=60
        )
        self.assertNotEqual(cold_err.returncode, 0)
        self.assertEqual(warm_err.returncode, cold_err.returncode)
        self.assertEqual(warm_err.stdout, cold_err.stdout)
        self.assertEqual(warm_err.stderr, cold_err.stderr)

        # 3. build + run built executable
        out_bin = self.root / "app_ok_bin"
        warm_build = subprocess.run(
            [KOVA, "build", str(proj), "-o", str(out_bin)],
            cwd=self.root, env=daemon_env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(warm_build.returncode, 0, warm_build.stdout + warm_build.stderr)
        self.assertTrue(out_bin.exists())
        run_built = subprocess.run([str(out_bin)], cwd=self.root, text=True, capture_output=True, timeout=15)
        self.assertEqual(run_built.returncode, 7)
        self.assertEqual(run_built.stdout, "hello from daemon run\n")

        # 4. kova run through daemon (captures stdout, program args after --, and non-zero exit code)
        args_proj = self._make_project(
            "app_args",
            'import std.os.{args}\n'
            'fn main() -> i64 {\n'
            '    let av = args()\n'
            '    defer av.drop()\n'
            '    let mut i: i64 = 1\n'
            '    while i < av.len() {\n'
            '        println("arg:" + av.index_get(i))\n'
            '        i += 1\n'
            '    }\n'
            '    return 7\n'
            '}\n',
        )
        warm_run = subprocess.run(
            [KOVA, "run", str(args_proj), "--", "hello", "--daemon"],
            cwd=self.root, env=daemon_env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(warm_run.returncode, 7, warm_run.stdout + warm_run.stderr)
        self.assertEqual(warm_run.stdout, "arg:hello\narg:--daemon\n")

        # 5. kova test through daemon
        test_file = self.root / "sample_test.kova"
        test_file.write_text("@test\nfn test_daemon_math() {\n    assert(2 + 2 == 4)\n}\n")
        warm_test = subprocess.run(
            [KOVA, "test", str(test_file)], cwd=self.root, env=daemon_env, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(warm_test.returncode, 0, warm_test.stdout + warm_test.stderr)

        # 6. --daemon flag without KOVA_DAEMON=1 env
        flag_check = subprocess.run(
            [KOVA, "check", "--daemon", str(proj)], cwd=self.root, env=base_env, text=True, capture_output=True, timeout=60
        )
        self.assertEqual(flag_check.returncode, 0, flag_check.stdout + flag_check.stderr)

        # Verify daemon served all 6 requests.
        status = json.loads(
            subprocess.run(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=base_env, text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertGreaterEqual(status["requests_served"], 6)

    def test_cwd_and_env_isolation_across_projects(self):
        sock = self._sock("iso.sock")
        base_env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))

        subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=base_env, check=True, capture_output=True, timeout=30,
        )

        proj_a = self._make_project(
            "proj_a",
            'import std.process.{env_get}\n'
            'fn main() -> i64 {\n'
            '    let v = env_get("KOVA_TEST_TAG") ?? { "unset" }\n'
            '    println("A:" + v)\n'
            '    return 11\n'
            '}\n',
        )
        proj_b = self._make_project(
            "proj_b",
            'import std.process.{env_get}\n'
            'fn main() -> i64 {\n'
            '    let v = env_get("KOVA_TEST_TAG") ?? { "unset" }\n'
            '    println("B:" + v)\n'
            '    return 22\n'
            '}\n',
        )

        env_a = dict(base_env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1", KOVA_TEST_TAG="alpha")
        env_b = dict(base_env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1")

        # Run relative "." in proj_a with KOVA_TEST_TAG=alpha
        res_a = subprocess.run(
            [KOVA, "run", "."], cwd=proj_a, env=env_a, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(res_a.returncode, 11, res_a.stdout + res_a.stderr)
        self.assertEqual(res_a.stdout, "A:alpha\n")

        # Run relative "." in proj_b WITHOUT KOVA_TEST_TAG -> must see "unset", not "alpha"!
        res_b = subprocess.run(
            [KOVA, "run", "."], cwd=proj_b, env=env_b, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(res_b.returncode, 22, res_b.stdout + res_b.stderr)
        self.assertEqual(res_b.stdout, "B:unset\n")

        # Relative build outputs stay inside their respective project CWDs.
        b_a = subprocess.run(
            [KOVA, "build", ".", "-o", "rel_out"], cwd=proj_a, env=env_a, text=True, capture_output=True, timeout=120
        )
        b_b = subprocess.run(
            [KOVA, "build", ".", "-o", "rel_out"], cwd=proj_b, env=env_b, text=True, capture_output=True, timeout=120
        )
        self.assertEqual(b_a.returncode, 0, b_a.stdout + b_a.stderr)
        self.assertEqual(b_b.returncode, 0, b_b.stdout + b_b.stderr)
        self.assertTrue((proj_a / "rel_out").exists())
        self.assertTrue((proj_b / "rel_out").exists())
        self.assertEqual(subprocess.run([str(proj_a / "rel_out")], capture_output=True).returncode, 11)
        self.assertEqual(subprocess.run([str(proj_b / "rel_out")], capture_output=True).returncode, 22)

    def test_autospawn_and_fail_open_fallback(self):
        sock = self._sock("auto.sock")
        proj = self._make_project("auto_p", "fn main() -> i64 { return 0 }\n")
        env = _clean_env(self.cache, KOVA_DAEMON="1", KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON_IDLE_SECS="30")

        self.assertFalse(sock.exists())
        res = subprocess.run(
            [KOVA, "check", str(proj)], cwd=self.root, env=env, text=True, capture_output=True, timeout=60
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(sock.exists())

        status = json.loads(
            subprocess.run(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=_clean_env(self.cache), text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertTrue(status["running"])
        self.assertGreaterEqual(status["requests_served"], 1)

        # Uncreatable socket path: parent is a regular file.
        blocker = self.root / "not_a_dir"
        blocker.write_text("x")
        bad_sock = blocker / "d.sock"
        fail_open = subprocess.run(
            [KOVA, "check", str(proj)],
            cwd=self.root,
            env=_clean_env(self.cache, KOVA_DAEMON="1", KOVA_DAEMON_SOCK=str(bad_sock)),
            text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(fail_open.returncode, 0, fail_open.stdout + fail_open.stderr)

        strict_fail = subprocess.run(
            [KOVA, "check", str(proj)],
            cwd=self.root,
            env=_clean_env(self.cache, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1", KOVA_DAEMON_SOCK=str(bad_sock)),
            text=True, capture_output=True, timeout=30,
        )
        self.assertNotEqual(strict_fail.returncode, 0)
        self.assertIn("daemon unavailable", strict_fail.stderr)

    def test_idle_ttl_auto_exit(self):
        sock = self._sock("idle.sock")
        env = _clean_env(self.cache)
        start = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "2", "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
        info = json.loads(start.stdout)
        self.assertTrue(info["running"])
        self.assertEqual(info["idle_ttl_ms"], 2000)

        # Wait past idle TTL; daemon should auto-exit and unlink its socket.
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and sock.exists():
            time.sleep(0.2)
        self.assertFalse(sock.exists(), "daemon socket should be unlinked after idle TTL")
        status = json.loads(
            subprocess.run(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=15,
            ).stdout
        )
        self.assertFalse(status["running"])

    def test_dev_session_registry_and_keepalive(self):
        sock = self._sock("dev.sock")
        env = _clean_env(self.cache)
        subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "2"],
            cwd=self.root, env=env, check=True, capture_output=True, timeout=30,
        )

        # Register via framed UDS protocol directly (as future `kova dev` will).
        reg = _uds_rpc(
            sock,
            {
                "op": "dev_register",
                "protocol_version": 2,
                "session_id": "dev-hot-1",
                "workspace_root": str(self.root / "ws"),
                "target": "ui_app",
                "hotpatch_sock": str(self.root / "hp.sock"),
                "watch_paths": ["src", "assets/theme.kova"],
            },
        )
        self.assertTrue(reg["ok"], reg)
        self.assertEqual(reg["session_id"], "dev-hot-1")
        self.assertEqual(reg["active_sessions"], 1)

        # Active dev session prevents idle auto-exit past 2s TTL.
        time.sleep(2.4)
        status = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
        self.assertTrue(status["running"])
        self.assertEqual(len(status["sessions"]), 1)
        sess = status["sessions"][0]
        self.assertEqual(sess["session_id"], "dev-hot-1")
        self.assertEqual(sess["workspace_root"], str(self.root / "ws"))
        self.assertEqual(sess["target"], "ui_app")
        self.assertEqual(sess["hotpatch_sock"], str(self.root / "hp.sock"))
        self.assertEqual(sess["watch_paths"], ["src", "assets/theme.kova"])

        # Unregister session cleanly.
        unreg = _uds_rpc(
            sock,
            {"op": "dev_unregister", "protocol_version": 2, "session_id": "dev-hot-1"},
        )
        self.assertTrue(unreg["ok"])
        self.assertTrue(unreg["removed"])
        self.assertEqual(unreg["active_sessions"], 0)

        status2 = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
        self.assertEqual(status2["sessions"], [])

    def test_warm_daemon_latency_vs_cold(self):
        sock = self._sock("bench.sock")
        proj = self._make_project(
            "bench_proj",
            'import helper.{val}\nfn main() -> i64 { return val() }\n',
            extra_mod='package helper\npub fn val() -> i64 { return 42 }\n',
        )
        out_bin = proj / "bench_bin"
        cold_env = _clean_env(self.cache, KEEL_NOOP_FASTPATH="1", KEEL_CGU_CACHE="1")
        daemon_env = dict(cold_env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1", KOVA_DAEMON_SOCK=str(sock))

        subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root, env=cold_env, check=True, capture_output=True, timeout=30,
        )

        # Warm up caches once before timing.
        subprocess.run([KOVA, "check", str(proj)], cwd=self.root, env=cold_env, check=True, capture_output=True)
        subprocess.run(
            [KOVA, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=cold_env, check=True, capture_output=True
        )
        subprocess.run(
            [KOVA, "build", str(proj), "-o", str(out_bin)], cwd=self.root, env=daemon_env, check=True, capture_output=True
        )

        def uds_exec(argv):
            env_pairs = [{"k": k, "v": v} for k, v in cold_env.items()]
            resp = _uds_rpc(
                sock,
                {
                    "op": "exec",
                    "protocol_version": 2,
                    "cwd": str(self.root),
                    "argv": argv,
                    "env": env_pairs,
                },
            )
            self.assertTrue(resp["ok"], resp)
            self.assertEqual(resp["exit_code"], 0, resp)
            return resp

        helper = proj / "src" / "helper.kova"
        check_args = ["check", str(proj)]
        build_args = ["build", str(proj), "-o", str(out_bin)]

        def measure(args, *, edit=False):
            def cli(env):
                subprocess.run([KOVA, *args], cwd=self.root, env=env, check=True, capture_output=True)

            runs = (lambda: cli(cold_env), lambda: cli(daemon_env), lambda: uds_exec(["kova", *args]))
            samples = [[], [], []]
            value = 100
            # Balance load changes and first/last position across all three paths.
            for order in permutations(range(len(runs))):
                for index in order:
                    if edit:
                        value += 1
                        helper.write_text(f"package helper\npub fn val() -> i64 {{ return {value} }}\n")
                    start = time.perf_counter()
                    runs[index]()
                    samples[index].append((time.perf_counter() - start) * 1000)
                    if edit:
                        self.assertEqual(subprocess.run([out_bin], timeout=5).returncode, value)
            return tuple(map(statistics.median, samples))

        # Prime the check worker and the RPC helper's compiler digest lookup.
        uds_exec(["kova", *check_args])
        cold_check_ms, daemon_cli_check_ms, daemon_uds_check_ms = measure(check_args)
        uds_exec(["kova", *build_args])
        cold_noop_ms, daemon_cli_noop_ms, daemon_uds_noop_ms = measure(build_args)

        def build_worker_pid():
            status = json.loads(subprocess.check_output(
                [KOVA, "daemon", "status", "--json"], env=daemon_env, timeout=10
            ))
            workers = [w for w in status["workers"] if w["pool"] == "llvm"]
            self.assertEqual(len(workers), 1, workers)
            return workers[0]["pid"]

        warm_pid = build_worker_pid()
        cold_edit_ms, daemon_cli_edit_ms, daemon_uds_edit_ms = measure(build_args, edit=True)
        self.assertEqual(build_worker_pid(), warm_pid)

        print(
            f"\n[bench] check:      cold={cold_check_ms:.1f}ms | KOVA_DAEMON=1={daemon_cli_check_ms:.1f}ms | UDS-RPC={daemon_uds_check_ms:.1f}ms"
            f"\n[bench] build noop: cold={cold_noop_ms:.1f}ms | KOVA_DAEMON=1={daemon_cli_noop_ms:.1f}ms | UDS-RPC={daemon_uds_noop_ms:.1f}ms"
            f"\n[bench] build edit: cold={cold_edit_ms:.1f}ms | KOVA_DAEMON=1={daemon_cli_edit_ms:.1f}ms | UDS-RPC={daemon_uds_edit_ms:.1f}ms"
        )
        # Direct UDS RPC must avoid dyld/startup overhead and beat cold CLI cleanly.
        self.assertLess(daemon_uds_check_ms, cold_check_ms)
        self.assertLess(daemon_uds_noop_ms, cold_noop_ms)
        self.assertLess(daemon_uds_edit_ms, cold_edit_ms)

    def test_default_socket_path_scoped_by_compiler_digest(self):
        env = _clean_env(self.cache)
        started = subprocess.run(
            [KOVA, "daemon", "start", "--idle-secs", "30", "--json"],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        info = json.loads(started.stdout)
        sock_path = Path(info["socket"])
        self._sockets.append(sock_path)
        short_digest = info["compiler_digest"][:16]
        self.assertEqual(sock_path.resolve(), (self.cache / "daemon" / f"kova-{short_digest}.sock").resolve())
        self.assertTrue(sock_path.exists())
        stopped = subprocess.run(
            [KOVA, "daemon", "stop", "--json"], cwd=self.root, env=env, text=True, capture_output=True, timeout=15
        )
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(sock_path.exists())

    def test_cold_election(self):
        sock = self._sock()
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        app = self.root / "app.kova"
        app.write_text("fn main() -> i64 { return 0 }\n")
        barrier = threading.Barrier(16)

        def invoke(i):
            args = ["daemon", "start"] if i % 2 else ["dev", app, "--once", "-o", f"out-{i}"]
            barrier.wait(timeout=10)
            result = subprocess.run([KOVA, *args, "--json"], cwd=self.root, env=env,
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            if i % 2:
                return json.loads(result.stdout)["pid"]
            events = [json.loads(row) for row in result.stdout.splitlines()]
            self.assertTrue(events[1]["daemon"] and events[1]["ok"], events)
            return json.loads(subprocess.check_output([KOVA, "daemon", "status", "--json"], env=env))["pid"]

        with ThreadPoolExecutor(max_workers=16) as pool:
            pids = list(pool.map(invoke, range(16)))
        self.assertEqual(len(set(pids)), 1, pids)
        status = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
        self.assertEqual(status["requests_served"], 8)
        self.assertEqual(status["watch_roots"], 0)
        print(f"cold election: {len(pids)}/16, pid={pids[0]}")

    def test_parallel_git_worktrees(self):
        sock = self._sock()
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1")
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, timeout=15)

        git("init", "-q")
        (repo / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
        git("add", "mod.kova")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        trees = [self.root / f"tree-{i}" for i in range(4)]
        for i, tree in enumerate(trees):
            git("worktree", "add", "-q", "--detach", str(tree))
            (tree / "src").mkdir()
            (tree / "src/main.kova").write_text(
                'package app\nimport std.process.{env_get}\nfn main() -> i64 {\n'
                '    println(env_get("WORKTREE_TAG") ?? { "missing" })\n'
                f'    return {10+i}\n}}\n'
            )
        barrier = threading.Barrier(4)

        def run(i):
            def cli(*args):
                return subprocess.run([KOVA, *args], env=dict(env, WORKTREE_TAG=str(i)),
                                      cwd=trees[i], capture_output=True, text=True, timeout=90)

            for args in (["check", "."], ["build", ".", "-o", "app-bin"]):
                barrier.wait(timeout=30)
                result = cli(*args)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(subprocess.run([trees[i] / "app-bin"], capture_output=True).returncode, 10 + i)
            result = cli("run", ".")
            self.assertEqual((result.returncode, result.stdout), (10 + i, f"{i}\n"), result.stderr)

        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = [pool.submit(run, i) for i in range(4)]
            peak = 0
            while any(not t.done() for t in tasks):
                info = json.loads(subprocess.check_output([KOVA, "daemon", "status", "--json"], env=env, timeout=10))
                if info.get("running"):
                    used = sum(w["grant"] for w in info["workers"])
                    self.assertEqual(used, info["tokens_in_use"])
                    self.assertLessEqual(used, info["cpu_budget"])
                    peak = max(peak, used)
                time.sleep(0.01)
            for task in tasks:
                task.result()
        info = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
        self.assertEqual(info["requests_served"], 12)
        self.assertGreater(peak, 0)
        pid = info["pid"]
        if sys.platform == "darwin":
            maps = subprocess.check_output(["lsof", "-p", str(pid)], text=True, timeout=15)
        else:
            maps = Path(f"/proc/{pid}/maps").read_text()
        for name in ("libkova_llvm_bridge", "libkova_llvm_bridge", "libLLVM", "liblld"):
            self.assertNotIn(name, maps)
        print(f"git worktrees: 4/4, pid={pid}, peak grants={peak}/{info['cpu_budget']}, LLVM mappings=0")

    def test_shared_watch_root_push_and_disconnect(self):
        sock = self._sock()
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        start = subprocess.check_output([KOVA, "daemon", "start", "--json"], env=env, timeout=20)
        digest = json.loads(start)["compiler_digest"].encode()

        def attach(index):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(conn.close)
            conn.settimeout(5)
            conn.connect(str(sock))
            for kind, data in [(1, digest), (3, json.dumps({
                "protocol_version": 2, "op": "dev_attach", "session_id": f"dev-{index}",
                "watch_paths": [str(self.root.resolve())],
            }).encode())]:
                conn.sendall(struct.pack("<IBBH", len(data), 2, kind, 1) + data)
                n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
                body = conn.recv(n, socket.MSG_WAITALL)
                self.assertEqual((version, tag, stream), (2, 2, 1), body)
            return conn

        a, b = attach(1), attach(2)
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 1)
        a.close()
        (self.root / "new.kova").write_text("package changed\\n")
        n, version, tag, stream = struct.unpack("<IBBH", b.recv(8, socket.MSG_WAITALL))
        self.assertEqual((version, tag, stream), (2, 6, 1))
        self.assertEqual(b.recv(n, socket.MSG_WAITALL).decode(), str(self.root.resolve()))
        b.close()
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 0)

    def test_singleflight_survives_leader_interrupt(self):
        sock = self._sock()
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock), KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1")
        dirs = [self.root / name for name in ("one", "two")]
        for d in dirs:
            d.mkdir()
            (d / "app.kova").write_text("package app\nfn main() -> i64 { return 1 }\n")
        check = [KOVA, "check", "app.kova"]
        subprocess.run(check, cwd=dirs[0], env=env, check=True, timeout=30, capture_output=True)

        def status():
            return json.loads(subprocess.check_output([KOVA, "daemon", "status", "--json"], env=env, timeout=10))

        def until(predicate):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                info = status()
                if predicate(info):
                    return
            self.fail(str(info))

        worker = status()["workers"][0]["pid"]
        os.kill(worker, signal.SIGSTOP)
        clients = []
        try:
            for i, d in enumerate(dirs):
                clients.append(subprocess.Popen(check, cwd=d, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
                until(lambda s: s["requests_served"] >= i + 2)
            self.assertEqual(status()["singleflight_hits"], 1)
            clients[0].send_signal(signal.SIGINT)
            clients[0].communicate(timeout=5)
            self.assertIn(clients[0].returncode, (130, -signal.SIGINT))
            os.kill(worker, signal.SIGCONT)
            output = clients[1].communicate(timeout=15)
            self.assertEqual(clients[1].returncode, 0, output)
            self.assertEqual(status()["workers"][0]["pid"], worker)
        finally:
            for proc in clients:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
            try:
                os.kill(worker, signal.SIGCONT)
            except ProcessLookupError:
                pass

    def test_query_workspace_isolation(self):
        sock = self._sock()
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))

        def check(name, value):
            directory = self.root / name
            directory.mkdir(exist_ok=True)
            entry = directory / "app.kova"
            if not entry.exists():
                entry.write_text(f"package app\npub fn value() -> i64 {{ return {value} }}\n")
            return json.loads(subprocess.check_output(
                [KOVA, "daemon", "query-check", entry, "--json"], cwd=self.root, env=env, timeout=30
            ))

        self.assertEqual(check("first", 1)["recomputed_pkgs"], 1)
        self.assertEqual(check("second", 2)["recomputed_pkgs"], 1)
        self.assertEqual(check("first", 1)["recomputed_pkgs"], 0)

    def test_sysroot_build_and_daemon_persistent_query_check(self):
        std_dir = self.root / "mini_std"
        std_dir.mkdir()
        (std_dir / "fast_math.kova").write_text(
            "package std.fast_math\n"
            "pub const FAST_SCALE: i64 = 100\n"
            "pub fn scale_val(x: i64) -> i64 { return x * FAST_SCALE }\n",
            encoding="utf-8",
        )
        bundle = self.root / "std.sysroot"
        base_env = _clean_env(self.cache)

        built = subprocess.run(
            [KOVA, "sysroot", "build", "--std-dir", str(std_dir), "-o", str(bundle), "--strict", "--json"],
            cwd=self.root, env=base_env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        binfo = json.loads(built.stdout)
        self.assertTrue(binfo["ok"])
        self.assertEqual(binfo["module_count"], 1)
        self.assertEqual(binfo["skipped_modules"], 0)
        self.assertTrue(bundle.is_file())

        verified = subprocess.run(
            [KOVA, "sysroot", "verify", str(bundle), "--json"],
            cwd=self.root, env=base_env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        vinfo = json.loads(verified.stdout)
        self.assertTrue(vinfo["ok"])
        self.assertEqual(vinfo["module_count"], 1)

        sock = self._sock("qdb.sock")
        denv = _clean_env(self.cache, KOVA_STD_SYSROOT=str(bundle), KOVA_DAEMON_SOCK=str(sock))
        started = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
            cwd=self.root, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        st = json.loads(started.stdout)
        self.assertIn("query_db", st)
        self.assertTrue(st["query_db"]["sysroot_loaded"])
        self.assertEqual(st["query_db"]["sysroot_modules"], 1)

        ws = self.root / "ws"
        ws.mkdir()
        lib_file = ws / "lib_a.kova"
        app_file = ws / "app.kova"
        lib_file.write_text(
            "package demo.lib_a\n"
            "import std.fast_math\n"
            "fn priv_bias() -> i64 { return 1 }\n"
            "pub fn compute(x: i64) -> i64 { return scale_val(x) + priv_bias() }\n",
            encoding="utf-8",
        )
        app_file.write_text(
            "package demo.app\n"
            "import demo.lib_a\n"
            "pub fn run_calc(v: i64) -> i64 { return compute(v) }\n",
            encoding="utf-8",
        )

        # 1. Cold query-check: user pkgs computed, pre-hydrated std.fast_math GREEN skipped.
        q1_proc = subprocess.run(
            [KOVA, "daemon", "query-check", str(app_file), "--socket", str(sock), "--json"],
            cwd=ws, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(q1_proc.returncode, 0, q1_proc.stdout + q1_proc.stderr)
        q1 = json.loads(q1_proc.stdout)
        self.assertTrue(q1["ok"])
        self.assertTrue(q1["sysroot_loaded"])
        self.assertEqual(q1["total_errors"], 0)
        self.assertEqual(q1["recomputed_pkgs"], 2)
        self.assertEqual(q1["green_skipped_pkgs"], 1)

        # 2. Warm unchanged query-check: 0 recomputed, all 3 GREEN skipped.
        q2_proc = subprocess.run(
            [KOVA, "daemon", "query-check", str(app_file), "--socket", str(sock), "--json"],
            cwd=ws, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(q2_proc.returncode, 0, q2_proc.stdout + q2_proc.stderr)
        q2 = json.loads(q2_proc.stdout)
        self.assertEqual(q2["recomputed_pkgs"], 0)
        self.assertEqual(q2["green_skipped_pkgs"], 3)

        # 3. Private body edit in lib_a triggers Red-Green early cutoff (app stays GREEN!).
        time.sleep(0.02)
        lib_file.write_text(
            "package demo.lib_a\n"
            "import std.fast_math\n"
            "fn priv_bias() -> i64 { return 42 }\n"
            "pub fn compute(x: i64) -> i64 { return scale_val(x) + priv_bias() }\n",
            encoding="utf-8",
        )
        q3_proc = subprocess.run(
            [KOVA, "daemon", "query-check", str(app_file), "--socket", str(sock), "--json"],
            cwd=ws, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(q3_proc.returncode, 0, q3_proc.stdout + q3_proc.stderr)
        q3 = json.loads(q3_proc.stdout)
        self.assertEqual(q3["recomputed_pkgs"], 1)
        self.assertEqual(q3["green_skipped_pkgs"], 2)
        self.assertGreaterEqual(q3["exports_green_cutoffs"], 1)

        # 4. KOVA_QUERY_CHECK=1 fastpath via `kova check` hits the warm daemon QueryDb.
        qenv = _clean_env(self.cache, KOVA_STD_SYSROOT=str(bundle), KOVA_DAEMON_SOCK=str(sock), KOVA_QUERY_CHECK="1")
        q4_proc = subprocess.run(
            [KOVA, "check", str(app_file), "--json"],
            cwd=ws, env=qenv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(q4_proc.returncode, 0, q4_proc.stdout + q4_proc.stderr)
        q4 = json.loads(q4_proc.stdout)
        self.assertEqual(q4["recomputed_pkgs"], 0)
        self.assertEqual(q4["green_skipped_pkgs"], 3)

        # 5. Type error reports non-zero exit code and diagnostic cleanly.
        bad_file = ws / "bad.kova"
        bad_file.write_text(
            "package demo.bad\n"
            "pub fn oops() -> i64 { return true }\n",
            encoding="utf-8",
        )
        q5_proc = subprocess.run(
            [KOVA, "daemon", "query-check", str(bad_file), "--socket", str(sock), "--json"],
            cwd=ws, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertNotEqual(q5_proc.returncode, 0)
        q5 = json.loads(q5_proc.stdout)
        self.assertGreater(q5["total_errors"], 0)
        self.assertTrue(q5["diagnostics"])

        repeated = subprocess.run(
            q5_proc.args, cwd=ws, env=denv, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(repeated.returncode, q5_proc.returncode)
        again = json.loads(repeated.stdout)
        self.assertEqual(again["total_errors"], q5["total_errors"])
        self.assertEqual(again["diagnostics"], q5["diagnostics"])

    def test_r11_attached_session_protected_from_replacement_and_unregister(self):
        sock = self._sock("r11-own.sock")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        start = subprocess.check_output(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
            cwd=self.root, env=env, timeout=20,
        )
        digest = json.loads(start)["compiler_digest"].encode()
        watch_dir = self.root / "watch_a"
        other_dir = self.root / "watch_b"
        watch_dir.mkdir()
        other_dir.mkdir()

        def attach(session_id: str, watch_paths: list[str]):
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(conn.close)
            conn.settimeout(5)
            conn.connect(str(sock))
            conn.sendall(struct.pack("<IBBH", len(digest), 2, 1, 1) + digest)
            n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
            hello_ack = conn.recv(n, socket.MSG_WAITALL)
            self.assertEqual((version, tag, stream), (2, 2, 1), hello_ack)
            req = json.dumps({
                "protocol_version": 2,
                "op": "dev_attach",
                "session_id": session_id,
                "workspace_root": str(watch_dir.resolve()),
                "watch_paths": watch_paths,
            }).encode()
            conn.sendall(struct.pack("<IBBH", len(req), 2, 3, 1) + req)
            n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
            body = json.loads(conn.recv(n, socket.MSG_WAITALL))
            self.assertEqual((version, stream), (2, 1), body)
            return conn, tag, body

        def expect_event(conn: socket.socket, expected_path: Path):
            n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
            self.assertEqual((version, tag, stream), (2, 6, 1))
            self.assertEqual(conn.recv(n, socket.MSG_WAITALL).decode(), str(expected_path.resolve()))

        def wait_status(predicate):
            deadline = time.monotonic() + 5.0
            last = None
            while time.monotonic() < deadline:
                last = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
                if predicate(last):
                    return last
                time.sleep(0.05)
            self.fail(f"daemon status did not satisfy predicate: {last}")

        # 1. Session A attaches with explicit ID "dev-1".
        conn_a, tag_a, body_a = attach("dev-1", [str(watch_dir.resolve())])
        self.assertEqual(tag_a, 2, body_a)
        self.assertTrue(body_a["ok"], body_a)
        self.assertEqual(body_a["session_id"], "dev-1")
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 1)

        # 2. Client B attempts dev_register with the same ID -> rejected; A still receives events.
        reg_conflict = _uds_rpc(sock, {
            "op": "dev_register",
            "protocol_version": 2,
            "session_id": "dev-1",
            "workspace_root": str(other_dir.resolve()),
            "watch_paths": [str(other_dir.resolve())],
        })
        self.assertFalse(reg_conflict["ok"], reg_conflict)
        (watch_dir / "after_register.kova").write_text("package a1\n")
        expect_event(conn_a, watch_dir)

        # 3. Client B attempts dev_attach with the same ID -> rejected before allocating new watch.
        conn_b, tag_b, body_b = attach("dev-1", [str(other_dir.resolve())])
        self.assertEqual(tag_b, 8, body_b)
        self.assertFalse(body_b["ok"], body_b)
        conn_b.close()
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 1)
        (watch_dir / "after_attach.kova").write_text("package a2\n")
        expect_event(conn_a, watch_dir)

        # 4. Client B requests dev_unregister for A -> refused; A remains attached and receives events.
        unreg_a = _uds_rpc(sock, {"op": "dev_unregister", "protocol_version": 2, "session_id": "dev-1"})
        self.assertFalse(unreg_a["removed"], unreg_a)
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 1)
        (watch_dir / "after_unregister.kova").write_text("package a3\n")
        expect_event(conn_a, watch_dir)

        # 5. Auto-assigned ID skips occupied "dev-1", and plain dev_register can still unregister via RPC.
        auto_reg = _uds_rpc(sock, {
            "op": "dev_register",
            "protocol_version": 2,
            "session_id": "",
            "workspace_root": str(other_dir.resolve()),
            "watch_paths": [str(other_dir.resolve())],
        })
        self.assertTrue(auto_reg["ok"], auto_reg)
        self.assertEqual(auto_reg["session_id"], "dev-2")
        unreg_plain = _uds_rpc(sock, {"op": "dev_unregister", "protocol_version": 2, "session_id": "dev-2"})
        self.assertTrue(unreg_plain["ok"], unreg_plain)
        self.assertTrue(unreg_plain["removed"], unreg_plain)
        self.assertEqual(unreg_plain["active_sessions"], 1)

        # 6. Failed attach sharing watch_dir rolls back its watch refcount cleanly.
        conn_fail, tag_fail, body_fail = attach(
            "r11-rollback", [str(watch_dir.resolve()), str(self.root / "nonexistent_watch_dir")]
        )
        self.assertEqual(tag_fail, 8, body_fail)
        self.assertFalse(body_fail["ok"], body_fail)
        conn_fail.close()
        self.assertEqual(_uds_rpc(sock, {"op": "status", "protocol_version": 2})["watch_roots"], 1)
        (watch_dir / "after_rollback.kova").write_text("package a4\n")
        expect_event(conn_a, watch_dir)

        # 7. After A disconnects and is reclaimed, the same ID can be reused.
        conn_a.close()
        wait_status(lambda s: s["watch_roots"] == 0 and s["sessions"] == [])
        conn_c, tag_c, body_c = attach("dev-1", [str(watch_dir.resolve())])
        self.assertEqual(tag_c, 2, body_c)
        self.assertTrue(body_c["ok"], body_c)
        self.assertEqual(body_c["session_id"], "dev-1")
        (watch_dir / "after_reattach.kova").write_text("package a5\n")
        expect_event(conn_c, watch_dir)
        conn_c.close()
        wait_status(lambda s: s["watch_roots"] == 0 and s["sessions"] == [])

    def test_r11_session_service_missing_root_guard(self):
        src = (ROOT / "compiler" / "daemon_session.kova").read_text(encoding="utf-8")
        svc_start = src.index("pub fn session_service(")
        close_start = src.index("pub fn session_close(")
        status_start = src.index("pub fn session_status(")
        svc_body = src[svc_start:close_start]
        close_body = src[close_start:status_start]

        # Must check root_index before indexing watches.roots and reclaim via internal close.
        self.assertNotIn("watches.roots.index_get(root_index(", svc_body)
        idx_pos = svc_body.index("root_index(watches.roots, path)")
        guard_pos = svc_body.index("if idx < 0", idx_pos)
        get_pos = svc_body.index("watches.roots.index_get(idx)", guard_pos)
        self.assertLess(idx_pos, guard_pos)
        self.assertLess(guard_pos, get_pos)
        self.assertIn("closed = true", svc_body[guard_pos:get_pos])
        self.assertIn("daemon_close_session(", svc_body)
        self.assertNotIn("daemon_unregister_session(", svc_body)
        self.assertIn("daemon_close_session(", close_body)
        self.assertNotIn("daemon_unregister_session(", close_body)


    def test_w50_dev_attach_delivers_all_ready_watch_paths_in_same_poll(self):
        sock = self._sock("w50-multiwatch.sock")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))
        start = subprocess.check_output(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
            cwd=self.root, env=env, timeout=20,
        )
        digest = json.loads(start)["compiler_digest"].encode()
        dir_a = self.root / "watch_multi_a"
        dir_b = self.root / "watch_multi_b"
        dir_a.mkdir()
        dir_b.mkdir()
        expected = {str(dir_a.resolve()), str(dir_b.resolve())}

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5.0)
            conn.connect(str(sock))
            conn.sendall(struct.pack("<IBBH", len(digest), 2, 1, 1) + digest)
            n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
            _ = conn.recv(n, socket.MSG_WAITALL)
            self.assertEqual((version, tag, stream), (2, 2, 1))
            req = json.dumps({
                "protocol_version": 2,
                "op": "dev_attach",
                "session_id": "w50-multi",
                "workspace_root": str(self.root.resolve()),
                "watch_paths": [str(dir_a.resolve()), str(dir_b.resolve())],
            }).encode()
            conn.sendall(struct.pack("<IBBH", len(req), 2, 3, 1) + req)
            n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
            body = json.loads(conn.recv(n, socket.MSG_WAITALL))
            self.assertEqual((version, tag, stream), (2, 2, 1), body)
            self.assertTrue(body["ok"], body)

            # Write both watched directories back-to-back so both WatchRoots become ready in one poll.
            (dir_a / "a.kova").write_text("package a\n")
            (dir_b / "b.kova").write_text("package b\n")

            received = set()
            deadline = time.monotonic() + 5.0
            while len(received) < 2 and time.monotonic() < deadline:
                n, version, tag, stream = struct.unpack("<IBBH", conn.recv(8, socket.MSG_WAITALL))
                payload = conn.recv(n, socket.MSG_WAITALL).decode()
                self.assertEqual((version, tag, stream), (2, 6, 1))
                received.add(payload)
            self.assertEqual(received, expected)

    def test_w50_scheduler_rss_throttled_persists_and_est_mb_overflow_fail_closed(self):
        # 1. Huge KOVA_DAEMON_HEAVY_JOB_EST_MB must fail-closed to heavy_limit == 1 (never overflow).
        # Use two concurrent uncached multi-function builds so heavy_active >= 1 is reliably observed.
        heavy_fns = "\n".join(f"fn work_{i}(x: i64) -> i64 {{ return x + {i} }}" for i in range(64))
        for idx, huge_est in enumerate(("9000000000000", "18446744073709551615")):
            sock = self._sock(f"w50-est-{idx}.sock")
            est_cache = self.root / f"cache_est_{idx}"
            est_cache.mkdir()
            env = _clean_env(
                est_cache,
                KOVA_DAEMON="1",
                KOVA_DAEMON_STRICT="1",
                KOVA_DAEMON_SOCK=str(sock),
                KOVA_DAEMON_HEAVY_SLOTS="3",
                KOVA_DAEMON_MAX_RSS_MB="4096",
                KOVA_DAEMON_HEAVY_JOB_EST_MB=huge_est,
                KOVA_NO_CACHE="1",
            )
            start = subprocess.run(
                [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
                cwd=self.root, env=env, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
            try:
                proj_a = self._make_project(
                    f"est_{idx}_a",
                    heavy_fns + f"\nfn main() -> i64 {{ return work_63({idx}) - {idx + 63} }}\n",
                )
                proj_b = self._make_project(
                    f"est_{idx}_b",
                    heavy_fns + f"\nfn main() -> i64 {{ return work_62({idx}) - {idx + 62} }}\n",
                )
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fa = pool.submit(
                        subprocess.run,
                        [KOVA, "build", str(proj_a), "-o", str(proj_a / "bin_a")],
                        cwd=proj_a, env=env, text=True, capture_output=True, timeout=120,
                    )
                    fb = pool.submit(
                        subprocess.run,
                        [KOVA, "build", str(proj_b), "-o", str(proj_b / "bin_b")],
                        cwd=proj_b, env=env, text=True, capture_output=True, timeout=120,
                    )
                    observed_limit = None
                    deadline = time.monotonic() + 20.0
                    while time.monotonic() < deadline and not (fa.done() and fb.done()):
                        st = _uds_rpc(sock, {"op": "status", "protocol_version": 2})
                        if st.get("heavy_active", 0) >= 1:
                            observed_limit = st.get("heavy_limit")
                            break
                        time.sleep(0.01)
                    ra = fa.result(timeout=120)
                    rb = fb.result(timeout=120)
                self.assertEqual(ra.returncode, 0, ra.stdout + ra.stderr)
                self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
                self.assertIsNotNone(
                    observed_limit,
                    f"failed to observe heavy_active >= 1 for huge est_mb={huge_est}",
                )
                self.assertEqual(
                    observed_limit,
                    1,
                    f"huge est_mb={huge_est} must clamp heavy_limit to 1",
                )
            finally:
                subprocess.run(
                    [KOVA, "daemon", "stop", "--socket", str(sock)],
                    cwd=self.root, env=env, capture_output=True, timeout=10,
                )

        # 2. High-watermark RSS throttling (>= 85% watermark, < 100% hard exit) must persist rss_throttled > 0.
        # Measure baseline daemon RSS on this host so KOVA_DAEMON_MAX_RSS_MB lands in the [85%, 100%) band.
        sock_probe = self._sock("w50-rss-probe.sock")
        env_probe = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock_probe))
        probe_out = subprocess.check_output(
            [KOVA, "daemon", "start", "--socket", str(sock_probe), "--idle-secs", "30", "--json"],
            cwd=self.root, env=env_probe, text=True, timeout=30,
        )
        rss_bytes = 0
        try:
            probe_pid = json.loads(probe_out)["pid"]
            statm = Path(f"/proc/{probe_pid}/statm")
            if statm.exists():
                rss_pages = int(statm.read_text().split()[1])
                rss_bytes = rss_pages * os.sysconf("SC_PAGE_SIZE")
            else:
                ps_out = subprocess.run(
                    ["ps", "-o", "rss=", "-p", str(probe_pid)],
                    text=True, capture_output=True, timeout=10,
                )
                if ps_out.returncode == 0 and ps_out.stdout.strip().isdigit():
                    rss_bytes = int(ps_out.stdout.strip()) * 1024
        finally:
            subprocess.run(
                [KOVA, "daemon", "stop", "--socket", str(sock_probe)],
                cwd=self.root, env=env_probe, capture_output=True, timeout=10,
            )
        if rss_bytes > 0:
            rss_mb = max(1, (rss_bytes + 1048575) // 1048576)
            # Pick watermark_mb such that rss_bytes >= 0.85 * watermark and rss_bytes <= watermark.
            # Example: rss_mb=20 -> watermark_mb=21 (85% = 17.85 MiB <= 20 MiB <= 21 MiB).
            watermark_mb = max(rss_mb + 1, int(rss_mb / 0.92))
            if rss_bytes < int(watermark_mb * 1048576 * 85 // 100):
                watermark_mb = rss_mb
        else:
            watermark_mb = 16
        sock_rss = self._sock("w50-rss.sock")
        env_rss = _clean_env(
            self.cache,
            KOVA_DAEMON="1",
            KOVA_DAEMON_STRICT="1",
            KOVA_DAEMON_SOCK=str(sock_rss),
            KOVA_DAEMON_HEAVY_SLOTS="3",
            KOVA_DAEMON_MAX_RSS_MB=str(watermark_mb),
        )
        start_rss = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock_rss), "--idle-secs", "30", "--json"],
            cwd=self.root, env=env_rss, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(start_rss.returncode, 0, start_rss.stdout + start_rss.stderr)
        try:
            p_a = self._make_project("rss_a", "fn main() -> i64 { return 1 }\n")
            p_b = self._make_project("rss_b", "fn main() -> i64 { return 2 }\n")
            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(
                    subprocess.run,
                    [KOVA, "build", str(p_a), "-o", str(p_a / "a_bin")],
                    cwd=p_a, env=env_rss, text=True, capture_output=True, timeout=120,
                )
                fb = pool.submit(
                    subprocess.run,
                    [KOVA, "build", str(p_b), "-o", str(p_b / "b_bin")],
                    cwd=p_b, env=env_rss, text=True, capture_output=True, timeout=120,
                )
                ra = fa.result(timeout=120)
                rb = fb.result(timeout=120)
            self.assertEqual(ra.returncode, 0, ra.stdout + ra.stderr)
            self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
            st_after = _uds_rpc(sock_rss, {"op": "status", "protocol_version": 2})
            self.assertGreater(st_after.get("rss_throttled", 0), 0, st_after)
        finally:
            subprocess.run(
                [KOVA, "daemon", "stop", "--socket", str(sock_rss)],
                cwd=self.root, env=env_rss, capture_output=True, timeout=10,
            )

if __name__ == "__main__":
    unittest.main()
