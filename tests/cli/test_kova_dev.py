"""End-to-end tests and latency checks for `kova dev` hot-reload closed loop."""

import json
import os
from pathlib import Path
import signal
import socket
import statistics
import struct
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()

KLHP_MAGIC = 0x50484C4B
KLHP_OP_QUERY_SYMBOLS = 1
KLHP_OP_STAGE_IMAGE = 5
KLHP_OP_COMMIT_IMAGE = 6


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
    env.update(
        KEEL_GLOBAL_CACHE_DIR=str(cache_dir),
        KEEL_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_STD_DIR=str(ROOT / "std"),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        KOVA_DAEMON_SOCK=str(cache_dir.parent / "auto.sock"),
    )
    env.update(extra)
    return env


def _recv_exact(conn: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on hotpatch UDS")
        buf.extend(chunk)
    return bytes(buf)


def _read_ndjson_until(proc: subprocess.Popen, predicate, events: list[dict], timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                stderr = proc.stderr.read() if proc.stderr else ""
                raise AssertionError(
                    f"kova dev exited early (rc={proc.returncode}) before matching event; "
                    f"events={events!r}, stderr={stderr!r}"
                )
            time.sleep(0.01)
            continue
        line = line.strip()
        if not line:
            continue
        evt = json.loads(line)
        events.append(evt)
        if predicate(evt):
            return evt
    stderr = ""
    try:
        proc.kill()
        _, stderr = proc.communicate(timeout=5)
    except Exception:
        pass
    raise AssertionError(f"timed out waiting for event; seen={events!r}, stderr={stderr!r}")


def _drain_ndjson(proc: subprocess.Popen, events: list[dict], timeout: float = 30.0) -> tuple[int, str]:
    out, err = proc.communicate(timeout=timeout)
    for line in out.splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return proc.returncode, err


def _wait_file_text(path: Path, expected: str, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8")
            if text == expected:
                return text
        time.sleep(0.02)
    actual = path.read_text(encoding="utf-8") if path.exists() else "<missing>"
    raise AssertionError(f"timed out waiting for {path} == {expected!r}, got {actual!r}")


def _write_marker_source(path: Path, marker: Path, tag: str) -> None:
    marker_esc = str(marker).replace("\\", "\\\\")
    path.write_text(
        'extern "C" fn fopen(path: String, mode: String) -> i64\n'
        'extern "C" fn fputs(text: String, file: i64) -> i32\n'
        'extern "C" fn fclose(file: i64) -> i32\n'
        'fn main() -> i64 {\n'
        f'    let f = unsafe {{ fopen("{marker_esc}", "wb") }}\n'
        '    if f != 0 {\n'
        f'        let _ = unsafe {{ fputs("{tag}", f) }}\n'
        '        let _ = unsafe {{ fclose(f) }}\n'
        '    }\n'
        '    return 0\n'
        '}\n',
        encoding="utf-8",
    )


@unittest.skipIf(os.name == "nt", "AF_UNIX kova dev tests require POSIX host")
class KovaDevTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="kdev-", dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self._sockets: list[Path] = [self.root / "auto.sock"]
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

    def _sock(self, name: str) -> Path:
        path = self.root / name
        self._sockets.append(path)
        return path

    def test_local_dependency_event_and_daemon_reconnect(self):
        env = _clean_env(self.cache)
        app, lib = self.root / "app", self.root / "libfoo"
        for root in (app, lib):
            (root / "src").mkdir(parents=True)
        (app / "mod.kova").write_text(
            'Mod { name: "app", deps: { libfoo: { path: "../libfoo" } } }\n'
        )
        (lib / "mod.kova").write_text('Mod { name: "libfoo" }\n')
        (app / "src/main.kova").write_text(
            "package app\nimport libfoo.{value}\nfn main() -> i64 { return value() }\n"
        )
        helper = lib / "src/libfoo.kova"

        def edit(n):
            helper.write_text(f"package libfoo\npub fn value() -> i64 {{ return {n} }}\n")

        def status():
            return json.loads(subprocess.check_output([KOVA, "daemon", "status", "--json"], env=env, timeout=5))

        edit(1)
        # The query builder resolves imports from src. Keep the watched file in the sibling dependency.
        (app / "src/libfoo.kova").symlink_to(helper)
        proc = subprocess.Popen([KOVA, "dev", app, "--cycles", "3", "--restart", "--json"],
                                cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1)
        events = []
        try:
            def event(name):
                item = _read_ndjson_until(proc, lambda e: e["event"] in (name, "error"), events)
                self.assertEqual(item["event"], name, item)
                return item

            event("restart")
            original = status()
            self.assertEqual(original["watch_roots"], 2)
            start = time.monotonic_ns()
            edit(2)
            change = event("change")
            elapsed = (time.monotonic_ns() - start) / 1e6
            self.assertIn("libfoo", str(change))
            event("restart")
            os.kill(original["pid"], signal.SIGKILL)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                info = status()
                if info.get("pid") != original["pid"] and info.get("sessions"):
                    break
            else:
                self.fail("dev did not reattach")
            edit(3)
            self.assertIn("libfoo", str(event("change")))
            event("restart")
            rc, stderr = _drain_ndjson(proc, events)
            self.assertEqual(rc, 0, stderr)
            print(f"path dependency edit to change={elapsed:.2f}ms, reconnect={original['pid']}->{info['pid']}")
            self.assertLess(elapsed, 50)
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)

    def test_rejects_no_daemon(self):
        res = subprocess.run([KOVA, "dev", "--once", "--no-daemon"], cwd=self.root,
                             env=_clean_env(self.cache), text=True, capture_output=True, timeout=10)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unknown option", res.stderr)
        self.assertFalse((self.root / "auto.sock").exists())

    def test_1_once_json_builds_entry_and_emits_structured_status(self):
        src = self.root / "hello.kova"
        out_bin = self.root / "hello_bin"
        src.write_text('fn main() -> i64 {\n    println("hello from kova dev once")\n    return 42\n}\n')

        res = subprocess.run(
            [KOVA, "dev", str(src), "--once", "--json", "-o", str(out_bin)],
            cwd=self.root,
            env=_clean_env(self.cache),
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["start", "build", "stop"], events)

        start_evt, build_evt, stop_evt = events
        self.assertEqual(start_evt["mode"], "once")
        self.assertTrue(start_evt["daemon"])
        self.assertTrue(build_evt["daemon"])
        self.assertGreaterEqual(start_evt["watched_files"], 1)

        self.assertTrue(build_evt["ok"])
        self.assertEqual(build_evt["cycle"], 1)
        self.assertEqual(build_evt["output"], str(out_bin))
        self.assertGreaterEqual(build_evt["elapsed_ms"], 0)

        self.assertEqual(stop_evt["cycles"], 1)
        self.assertEqual(stop_evt["reason"], "once")

        self.assertTrue(out_bin.exists())
        run_res = subprocess.run([str(out_bin)], cwd=self.root, text=True, capture_output=True, timeout=15)
        self.assertEqual(run_res.returncode, 42)
        self.assertEqual(run_res.stdout, "hello from kova dev once\n")

    def test_2_cycles_restart_detects_edit_rebuilds_and_restarts(self):
        app_dir = self.root / "restart_app"
        app_dir.mkdir()
        src = app_dir / "main.kova"
        marker = self.root / "restart_marker.txt"
        _write_marker_source(src, marker, "v1")

        proc = subprocess.Popen(
            [KOVA, "dev", str(src), "--cycles", "2", "--restart", "--json"],
            cwd=self.root,
            env=_clean_env(self.cache),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        r1 = _read_ndjson_until(proc, lambda e: e.get("event") == "restart" and e.get("cycle") == 1, events)
        self.assertTrue(r1["ok"], r1)
        self.assertGreater(r1["pid"], 0)
        _wait_file_text(marker, "v1")

        # Edit source to v2 and ensure mtime/content change is picked up on cycle 2.
        time.sleep(0.05)
        _write_marker_source(src, marker, "v2")

        rc, stderr = _drain_ndjson(proc, events, timeout=60.0)
        self.assertEqual(rc, 0, f"events={events!r} stderr={stderr!r}")

        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["start", "build", "restart", "change", "build", "restart", "stop"], events)
        r2 = [e for e in events if e["event"] == "restart"][1]
        self.assertTrue(r2["ok"], r2)
        self.assertGreater(r2["pid"], 0)
        self.assertNotEqual(r2["pid"], r1["pid"])
        self.assertGreaterEqual(r2["elapsed_ms"], 0)
        _wait_file_text(marker, "v2")

    def test_3_compile_error_resilience_recovers_on_next_save(self):
        app_dir = self.root / "err_app"
        app_dir.mkdir()
        src = app_dir / "main.kova"
        marker = self.root / "recovered_marker.txt"
        # Introduce a compile error on cycle 1.
        src.write_text('fn main() -> i64 {\n    return "not_an_int"\n}\n', encoding="utf-8")

        proc = subprocess.Popen(
            [KOVA, "dev", str(src), "--cycles", "2", "--restart", "--json"],
            cwd=self.root,
            env=_clean_env(self.cache),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        err_evt = _read_ndjson_until(proc, lambda e: e.get("event") == "error" and e.get("cycle") == 1, events)
        self.assertFalse(err_evt["ok"])
        self.assertNotEqual(err_evt["exit_code"], 0)
        self.assertTrue(err_evt["diagnostics"], err_evt)
        # Process must stay alive waiting for the next save.
        self.assertIsNone(proc.poll())

        # Fix the error to trigger recovery on cycle 2.
        time.sleep(0.05)
        _write_marker_source(src, marker, "recovered")

        rc, stderr = _drain_ndjson(proc, events, timeout=60.0)
        self.assertEqual(rc, 0, f"events={events!r} stderr={stderr!r}")

        kinds = [e["event"] for e in events]
        self.assertEqual(kinds, ["start", "error", "change", "build", "restart", "stop"], events)
        build2 = [e for e in events if e["event"] == "build"][0]
        self.assertTrue(build2["ok"])
        self.assertEqual(build2["cycle"], 2)
        _wait_file_text(marker, "recovered")

    def test_4_daemon_integration_registers_and_unregisters_dev_session(self):
        sock = self._sock("dev-daemon.sock")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock))

        started = subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "30", "--json"],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)

        proj = self.root / "daemon_proj"
        src_dir = proj / "src"
        src_dir.mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "daemon_proj", paths: ["src"] }\n', encoding="utf-8")
        main_src = src_dir / "main.kova"
        marker = self.root / "daemon_marker.txt"
        _write_marker_source(main_src, marker, "daemon-v1")

        proc = subprocess.Popen(
            [KOVA, "dev", str(proj), "--cycles", "2", "--restart", "--socket", str(sock), "--json"],
            cwd=self.root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        start_evt = _read_ndjson_until(proc, lambda e: e.get("event") == "start", events)
        self.assertTrue(start_evt["daemon"], start_evt)
        self.assertTrue(start_evt["session_id"], start_evt)

        _read_ndjson_until(proc, lambda e: e.get("event") == "restart" and e.get("cycle") == 1, events)
        _wait_file_text(marker, "daemon-v1")

        # While kova dev is active, daemon status must report its live DevSession.
        status_during = json.loads(
            subprocess.run(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root,
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=True,
            ).stdout
        )
        self.assertTrue(status_during["running"])
        self.assertEqual(len(status_during["sessions"]), 1, status_during)
        sess = status_during["sessions"][0]
        self.assertEqual(sess["session_id"], start_evt["session_id"])
        self.assertEqual(Path(sess["workspace_root"]).resolve(), proj.resolve())
        self.assertGreaterEqual(status_during["requests_served"], 1)

        # Trigger cycle 2 so kova dev finishes and unregisters cleanly.
        time.sleep(0.05)
        _write_marker_source(main_src, marker, "daemon-v2")

        rc, stderr = _drain_ndjson(proc, events, timeout=60.0)
        self.assertEqual(rc, 0, f"events={events!r} stderr={stderr!r}")
        _wait_file_text(marker, "daemon-v2")

        build_events = [e for e in events if e["event"] == "build"]
        self.assertEqual(len(build_events), 2, events)
        self.assertTrue(all(e["daemon"] for e in build_events), build_events)

        status_after = json.loads(
            subprocess.run(
                [KOVA, "daemon", "status", "--socket", str(sock), "--json"],
                cwd=self.root,
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=True,
            ).stdout
        )
        self.assertEqual(status_after["sessions"], [], status_after)
        self.assertGreaterEqual(status_after["requests_served"], 2)

    def test_5_hotpatch_uds_unavailable_and_mock_listener(self):
        app_dir = self.root / "hp_app"
        app_dir.mkdir()
        src = app_dir / "main.kova"
        src.write_text('fn main() -> i64 { return 10 }\n', encoding="utf-8")

        # Part A: Missing UDS listener -> graceful fallback report without crashing.
        missing_sock = self.root / "missing-hp.sock"
        res_unavail = subprocess.run(
            [KOVA, "dev", str(src), "--once", "--hotpatch-sock", str(missing_sock), "--json"],
            cwd=self.root,
            env=_clean_env(self.cache),
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(res_unavail.returncode, 0, res_unavail.stdout + res_unavail.stderr)
        evts_a = [json.loads(line) for line in res_unavail.stdout.splitlines() if line.strip()]
        hp_a = [e for e in evts_a if e["event"] == "hotpatch"]
        self.assertEqual(len(hp_a), 1, evts_a)
        self.assertFalse(hp_a[0]["ok"])
        self.assertEqual(hp_a[0]["mode"], "unavailable")
        self.assertEqual(hp_a[0]["socket"], str(missing_sock))

        # Part B: Live mock KLHP UDS listener across 2 hotpatch cycles.
        hp_sock = self.root / "live-hp.sock"
        received_ops: list[int] = []
        committed_images: list[bytes] = []
        stop_server = threading.Event()

        def mock_listener():
            tx = 100
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                srv.bind(str(hp_sock))
                srv.listen(8)
                srv.settimeout(0.1)
                while not stop_server.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        conn.settimeout(5.0)
                        try:
                            hdr = _recv_exact(conn, 12)
                            magic, op, _rsv, payload_len = struct.unpack("<IHHI", hdr)
                            if magic != KLHP_MAGIC:
                                continue
                            received_ops.append(op)
                            if op == KLHP_OP_QUERY_SYMBOLS:
                                # Close so kova dev exercises the KLHP image-staging fallback path cleanly.
                                continue
                            if op == KLHP_OP_STAGE_IMAGE:
                                img = _recv_exact(conn, payload_len)
                                tx += 1
                                conn.sendall(struct.pack("<IIQ", 0, 0, tx))
                                hdr2 = _recv_exact(conn, 12)
                                magic2, op2, _rsv2, len2 = struct.unpack("<IHHI", hdr2)
                                if magic2 == KLHP_MAGIC and op2 == KLHP_OP_COMMIT_IMAGE and len2 == 8:
                                    (commit_tx,) = struct.unpack("<Q", _recv_exact(conn, 8))
                                    if commit_tx == tx:
                                        committed_images.append(img)
                                        conn.sendall(struct.pack("<IIQ", 0, 0, tx))
                        except Exception:
                            continue

        server_thread = threading.Thread(target=mock_listener, daemon=True)
        server_thread.start()
        deadline = time.monotonic() + 5.0
        while not hp_sock.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(hp_sock.exists())

        try:
            proc = subprocess.Popen(
                [KOVA, "dev", str(src), "--cycles", "2", "--hotpatch-sock", str(hp_sock),
                 "--json"],
                cwd=self.root,
                env=_clean_env(self.cache),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            evts_b: list[dict] = []
            hp1 = _read_ndjson_until(proc, lambda e: e.get("event") == "hotpatch" and e.get("cycle") == 1, evts_b)
            self.assertTrue(hp1["ok"], hp1)
            self.assertEqual(hp1["mode"], "image")
            self.assertEqual(hp1["epoch"], 1)

            time.sleep(0.05)
            src.write_text('fn main() -> i64 { return 20 }\n', encoding="utf-8")

            rc, stderr = _drain_ndjson(proc, evts_b, timeout=60.0)
            self.assertEqual(rc, 0, f"events={evts_b!r} stderr={stderr!r}")
            hp_all = [e for e in evts_b if e["event"] == "hotpatch"]
            self.assertEqual(len(hp_all), 2, evts_b)
            self.assertTrue(hp_all[1]["ok"], hp_all[1])
            self.assertEqual(hp_all[1]["epoch"], 2)
        finally:
            stop_server.set()
            server_thread.join(timeout=5.0)

        # Verify both JITLink QUERY_SYMBOLS probe and KLHP STAGE_IMAGE commit occurred.
        self.assertIn(KLHP_OP_QUERY_SYMBOLS, received_ops)
        self.assertIn(KLHP_OP_STAGE_IMAGE, received_ops)
        self.assertEqual(len(committed_images), 2)

        # Verify the committed images are runnable executables with updated return codes.
        for idx, expected_rc in enumerate([10, 20]):
            img_path = self.root / f"committed_{idx}"
            img_path.write_bytes(committed_images[idx])
            img_path.chmod(0o755)
            run_img = subprocess.run([str(img_path)], cwd=self.root, capture_output=True, timeout=15)
            self.assertEqual(run_img.returncode, expected_rc)

    def test_6_hot_reload_cycle_latency_measurement(self):
        sock = self._sock("lat-daemon.sock")
        env = _clean_env(self.cache, KOVA_DAEMON_SOCK=str(sock), KEEL_NOOP_FASTPATH="1", KEEL_CGU_CACHE="1")
        subprocess.run(
            [KOVA, "daemon", "start", "--socket", str(sock), "--idle-secs", "60"],
            cwd=self.root,
            env=env,
            check=True,
            capture_output=True,
            timeout=30,
        )

        proj = self.root / "lat_proj"
        src_dir = proj / "src"
        src_dir.mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "lat_proj", paths: ["src"] }\n', encoding="utf-8")
        (src_dir / "main.kova").write_text(
            'import helper.{val}\nfn main() -> i64 { return val() }\n',
            encoding="utf-8",
        )
        helper = src_dir / "helper.kova"

        def run_session(extra_args: list[str], cycles: int = 4) -> list[dict]:
            helper.write_text('package helper\npub fn val() -> i64 { return 1 }\n', encoding="utf-8")
            proc = subprocess.Popen(
                [KOVA, "dev", str(proj), "--cycles", str(cycles), "--restart", "--json"]
                + extra_args,
                cwd=self.root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            evts: list[dict] = []
            for c in range(1, cycles + 1):
                _read_ndjson_until(proc, lambda e, cyc=c: e.get("event") == "restart" and e.get("cycle") == cyc, evts)
                if c < cycles:
                    time.sleep(0.03)
                    helper.write_text(
                        f'package helper\npub fn val() -> i64 {{ return {c + 1} }}\n',
                        encoding="utf-8",
                    )
            rc, stderr = _drain_ndjson(proc, evts, timeout=60.0)
            self.assertEqual(rc, 0, f"events={evts!r} stderr={stderr!r}")
            return evts

        daemon_evts = run_session(["--socket", str(sock)], cycles=4)

        def summarize(evts: list[dict]) -> tuple[int, float, float]:
            builds = [e for e in evts if e["event"] == "build"]
            restarts = [e for e in evts if e["event"] == "restart"]
            init_ms = builds[0]["elapsed_ms"]
            inc_build_med = statistics.median([b["elapsed_ms"] for b in builds[1:]])
            restart_med = statistics.median([r["elapsed_ms"] for r in restarts[1:]])
            return init_ms, inc_build_med, restart_med

        d_init, d_inc, d_rst = summarize(daemon_evts)
        print(
            f"\n[kova dev latency] warm-daemon: init={d_init}ms | incr_build_med={d_inc:.1f}ms | restart_med={d_rst:.1f}ms"
        )
        self.assertGreaterEqual(d_inc, 0)

    def test_7_restart_terminates_long_running_child_cleanly(self):
        app_dir = self.root / "srv_app"
        app_dir.mkdir()
        src = app_dir / "main.kova"
        marker = self.root / "srv_marker.txt"

        def write_server(tag: str) -> None:
            marker_esc = str(marker).replace("\\", "\\\\")
            src.write_text(
                'extern "C" fn fopen(path: String, mode: String) -> i64\n'
                'extern "C" fn fputs(text: String, file: i64) -> i32\n'
                'extern "C" fn fclose(file: i64) -> i32\n'
                'extern "C" fn usleep(usec: u32) -> i32\n'
                'fn main() -> i64 {\n'
                f'    let f = unsafe {{ fopen("{marker_esc}", "wb") }}\n'
                '    if f != 0 {\n'
                f'        let _ = unsafe {{ fputs("{tag}", f) }}\n'
                '        let _ = unsafe {{ fclose(f) }}\n'
                '    }\n'
                '    while true { let _ = unsafe { usleep(20000) } }\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )

        write_server("srv-v1")
        proc = subprocess.Popen(
            [KOVA, "dev", str(src), "--cycles", "2", "--restart", "--json"],
            cwd=self.root,
            env=_clean_env(self.cache),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        r1 = _read_ndjson_until(proc, lambda e: e.get("event") == "restart" and e.get("cycle") == 1, events)
        pid1 = r1["pid"]
        self.assertGreater(pid1, 0)
        _wait_file_text(marker, "srv-v1")
        # Child 1 should still be alive while kova dev waits for edits.
        os.kill(pid1, 0)

        time.sleep(0.05)
        write_server("srv-v2")
        rc, stderr = _drain_ndjson(proc, events, timeout=60.0)
        self.assertEqual(rc, 0, f"events={events!r} stderr={stderr!r}")
        r2 = [e for e in events if e["event"] == "restart"][1]
        pid2 = r2["pid"]
        self.assertNotEqual(pid1, pid2)
        _wait_file_text(marker, "srv-v2")

        # Both child 1 (killed on cycle 2) and child 2 (killed on dev exit) must be gone.
        for pid in (pid1, pid2):
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


    def test_8_dev_cleans_staging_dir_and_symbol_files_on_exit(self):
        app_dir = self.root / "cleanup_app"
        app_dir.mkdir()
        src = app_dir / "main.kova"
        src.write_text('fn main() -> i64 { return 0 }\n', encoding="utf-8")
        isolated_tmp = self.root / "dev_tmp"
        isolated_tmp.mkdir()
        env = _clean_env(self.cache, TMPDIR=str(isolated_tmp))

        res = subprocess.run(
            [KOVA, "dev", str(src), "--once", "--json"],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        once_events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        once_builds = [e for e in once_events if e.get("event") == "build"]
        self.assertEqual(len(once_builds), 1, f"once_events={once_events!r}")
        once_staging_dir = Path(once_builds[0]["output"]).parent.resolve()
        self.assertEqual(once_staging_dir.parent, isolated_tmp.resolve())
        self.assertFalse(once_staging_dir.exists(), f"staging dir still exists: {once_staging_dir}")
        self.assertEqual(list(isolated_tmp.iterdir()), [])

        marker = self.root / "cleanup_marker.txt"
        _write_marker_source(src, marker, "v1")
        proc = subprocess.Popen(
            [KOVA, "dev", str(src), "--cycles", "2", "--restart", "--json"],
            cwd=self.root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        events: list[dict] = []
        _read_ndjson_until(proc, lambda e: e.get("event") == "restart" and e.get("cycle") == 1, events)
        _wait_file_text(marker, "v1")
        time.sleep(0.05)
        _write_marker_source(src, marker, "v2")
        rc, stderr = _drain_ndjson(proc, events, timeout=60.0)
        self.assertEqual(rc, 0, f"events={events!r} stderr={stderr!r}")
        _wait_file_text(marker, "v2")
        restart_builds = [e for e in events if e.get("event") == "build"]
        self.assertEqual(len(restart_builds), 2, f"events={events!r}")
        for build_ev in restart_builds:
            staging_dir = Path(build_ev["output"]).parent.resolve()
            self.assertEqual(staging_dir.parent, isolated_tmp.resolve())
            self.assertFalse(staging_dir.exists(), f"staging dir still exists: {staging_dir}")
        self.assertEqual(list(isolated_tmp.iterdir()), [])

if __name__ == "__main__":
    unittest.main()
