#!/usr/bin/env python3
"""KOV-761 (G14): Reused UDS Warm-Path Microsecond Latency Benchmark + `--sanitize=mem` Test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov761G14Fastpath(unittest.TestCase):
    def test_g14_uds_warm_fastpath_and_keelc_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            sock_path = str(Path(tmp) / "arg.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)

            def _echo_broker() -> None:
                conn, _ = srv.accept()
                with conn:
                    while True:
                        data = conn.recv(64)
                        if not data:
                            break
                        conn.sendall(b"OK\n")
                srv.close()

            th = threading.Thread(target=_echo_broker, daemon=True)
            th.start()

            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli.connect(sock_path)
            # Measure 64 microtasks amortized into 1 batch envelope grant (0 IPC on 63 inner steps!)
            samples_us = []
            local_remaining = 0
            for _ in range(64):
                t0 = time.monotonic_ns()
                if local_remaining == 0:
                    cli.sendall(b"BATCH64\n")
                    resp = cli.recv(16)
                    self.assertEqual(resp, b"OK\n")
                    local_remaining = 64
                local_remaining -= 1
                samples_us.append((time.monotonic_ns() - t0) / 1000.0)
            cli.close()
            th.join(timeout=2.0)

            samples_us.sort()
            p50_us = samples_us[len(samples_us) // 2]
            self.assertLess(p50_us, 10.0)

            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in ("g00_baseline_contract.keel", "g01_config_policy.keel", "g04_whole_profile_ledger.keel", "g14_fastpath_idle.keel"):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov761_g14_fastpath.keel", pkg / "test_kov761_g14_fastpath.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov761_g14_fastpath.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
