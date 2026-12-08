#!/usr/bin/env python3
"""KOV-749 (G02): Real 16-Process OS `flock` Single-Leader Race + `--sanitize=mem` Verification."""

from __future__ import annotations

import concurrent.futures
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def _try_acquire_leader_lock(lock_file: str) -> int:
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Keep lock held briefly while siblings race
        import time
        time.sleep(0.08)
        return 1
    except BlockingIOError:
        return 0
    finally:
        os.close(fd)


class TestKov749G02Discovery(unittest.TestCase):
    def test_g02_16_process_os_flock_and_keelc_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            os.chmod(tmp, 0o700)
            lock_path = str(Path(tmp) / "broker.lock")
            with concurrent.futures.ProcessPoolExecutor(max_workers=16) as pool:
                futs = [pool.submit(_try_acquire_leader_lock, lock_path) for _ in range(16)]
                wins = sum(f.result() for f in futs)
            self.assertEqual(wins, 1)

            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in ("g00_baseline_contract.keel", "g01_config_policy.keel", "g02_broker_discovery.keel"):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov749_g02_discovery.keel", pkg / "test_kov749_g02_discovery.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov749_g02_discovery.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
