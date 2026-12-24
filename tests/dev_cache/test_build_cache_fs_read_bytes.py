#!/usr/bin/env python3
"""Regression test runner for BuildCacheFs.read_bytes (FINDING-5)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
RT_LIB = Path(os.environ.get("KOVA_RT_LIB", ROOT / "build" / "libkova_rt.a")).resolve()


def make_pattern(length: int, seed: int) -> bytes:
    if length == 0:
        return b""
    buf = bytearray(length)
    buf[0] = seed
    buf[length // 2] = (seed + length // 2) % 251
    buf[length - 1] = (seed + length - 1) % 251
    return bytes(buf)


class BuildCacheFsReadBytesTests(unittest.TestCase):
    def test_exact_reads_limits_and_confinement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-cas-fs-", dir="/tmp") as tmp:
            root = Path(tmp)
            cas_dir = root / "cas"
            cas_dir.mkdir()
            (cas_dir / "blob_0.bin").write_bytes(make_pattern(0, 0))
            (cas_dir / "blob_4096.bin").write_bytes(make_pattern(4096, 17))
            (cas_dir / "blob_4097.bin").write_bytes(make_pattern(4097, 29))
            (cas_dir / "blob_1m.bin").write_bytes(make_pattern(1048576, 53))
            outside = root / "outside.bin"
            outside.write_bytes(b"secret-outside")
            (cas_dir / "escape_link.bin").symlink_to(outside)

            out_bin = root / "test_build_cache_fs_read_bytes"
            env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
            env.update(
                KEEL_NO_CACHE="1",
                KOVA_SOURCE_ROOT=str(ROOT),
                KEEL_SOURCE_ROOT=str(ROOT),
                KEEL_INSTALLED_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
                KEEL_STD_DIR=str(ROOT / "std"),
                TEST_CAS_FS_DIR=str(cas_dir),
            )
            if RT_LIB.exists():
                env["KOVA_RT_LIB"] = str(RT_LIB)

            build = subprocess.run(
                [str(KOVA), "build", str(ROOT / "tests/dev_cache/test_build_cache_fs_read_bytes.kova"), "-o", str(out_bin)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(build.returncode, 0, f"{build.stdout}\n{build.stderr}")

            run = subprocess.run([str(out_bin)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, f"binary exited {run.returncode}\n{run.stdout}\n{run.stderr}")


if __name__ == "__main__":
    unittest.main()
