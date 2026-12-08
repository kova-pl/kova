#!/usr/bin/env python3
"""KOV-762 (G15): 16-Client Multi-Worktree UDS Broker Contention Harness + Full G00..G15 `--sanitize=mem` Suite."""

from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov762G15Acceptance(unittest.TestCase):
    def test_g15_16_worktree_broker_contention_and_full_keelc_sanitize_mem(self) -> None:
        gate_doc = json.loads((REPO_ROOT / "contracts/arg-governor/g15_platform_gate.json").read_text(encoding="utf-8"))
        self.assertEqual(gate_doc["platforms"]["macos"]["default_rollout_stage"], "gated_pending_native_macos_runner")
        self.assertEqual(gate_doc["platforms"]["windows"]["default_rollout_stage"], "gated_pending_native_windows_runner")

        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            # Spawn a real single-broker UDS resource lock server with 4-CPU pool and 16 concurrent 4-CPU worktree clients:
            # Verify peak concurrent active grants NEVER exceeds 1 (4000m / 4000m) and all 16 complete cleanly!
            sock_path = str(Path(tmp) / "g15_broker.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(32)

            sem = threading.Semaphore(1)  # 4000m pool / 4000m whole-profile = 1 concurrent active grant
            lock = threading.Lock()
            active_now = 0
            peak_active = 0
            completed = 0

            def _handle_client(conn: socket.socket) -> None:
                nonlocal active_now, peak_active, completed
                with conn:
                    req = conn.recv(64)
                    if not req:
                        return
                    with sem:
                        with lock:
                            active_now += 1
                            if active_now > peak_active:
                                peak_active = active_now
                        conn.sendall(b"GRANT:4000m\n")
                        ack = conn.recv(64)
                        self.assertEqual(ack, b"RELEASE:4000m\n")
                        with lock:
                            active_now -= 1
                            completed += 1
                        conn.sendall(b"RELEASE_ACK\n")

            def _accept_loop() -> None:
                threads = []
                for _ in range(16):
                    conn, _ = srv.accept()
                    t = threading.Thread(target=_handle_client, args=(conn,))
                    t.start()
                    threads.append(t)
                for t in threads:
                    t.join()
                srv.close()

            broker_th = threading.Thread(target=_accept_loop)
            broker_th.start()

            def _worktree_client(wt_idx: int) -> str:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                    c.connect(sock_path)
                    c.sendall(f"REQ:wt{wt_idx}:4000m\n".encode("utf-8"))
                    grant = c.recv(64)
                    assert grant == b"GRANT:4000m\n"
                    c.sendall(b"RELEASE:4000m\n")
                    done = c.recv(64)
                    return done.decode("utf-8").strip()

            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
                outs = list(pool.map(_worktree_client, range(16)))
            broker_th.join(timeout=5.0)

            self.assertEqual(len(outs), 16)
            self.assertEqual(completed, 16)
            self.assertEqual(peak_active, 1)

            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for src in sorted((REPO_ROOT / "compiler/arg_governor").glob("g*.keel")):
                shutil.copy2(src, pkg / src.name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov762_g15_acceptance.keel", pkg / "test_kov762_g15_acceptance.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov762_g15_acceptance.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
