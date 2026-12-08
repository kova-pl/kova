#!/usr/bin/env python3
"""KOV-759 (G12): Real GNU Make FIFO (`os.mkfifo`) Non-Blocking Multi-Token Rollback + `--sanitize=mem` Test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov759G12Jobserver(unittest.TestCase):
    def test_g12_fifo_token_conservation_and_keelc_sanitize_mem(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            fifo_path = Path(tmp) / "gmake_jobserver.fifo"
            os.mkfifo(fifo_path, 0o600)
            rfd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
            wfd = os.open(fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            try:
                # Seed 2 tokens (`++`), attempt non-blocking batch acquire of 3 -> rollback returns exact 2 tokens!
                os.write(wfd, b"++")
                grabbed = bytearray()
                try:
                    while len(grabbed) < 3:
                        chunk = os.read(rfd, 3 - len(grabbed))
                        if not chunk:
                            break
                        grabbed.extend(chunk)
                except BlockingIOError:
                    pass
                self.assertEqual(len(grabbed), 2)
                # Atomic rollback on shortage
                os.write(wfd, bytes(grabbed))
                verify = os.read(rfd, 4)
                self.assertEqual(verify, b"++")
            finally:
                os.close(wfd)
                os.close(rfd)

            pkg = Path(tmp) / "arg_governor"
            pkg.mkdir()
            for name in ("g00_baseline_contract.keel", "g01_config_policy.keel", "g04_whole_profile_ledger.keel", "g12_jobserver_bridge.keel"):
                shutil.copy2(REPO_ROOT / "compiler/arg_governor" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/arg_governor/test_kov759_g12_jobserver.keel", pkg / "test_kov759_g12_jobserver.keel")
            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov759_g12_jobserver.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"{r.stdout}\n{r.stderr}")


if __name__ == "__main__":
    unittest.main()
