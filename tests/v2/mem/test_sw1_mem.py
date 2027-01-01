#!/usr/bin/env python3
"""CTest runner for Compiler v2 SW1 MemManager & ArtifactStore test suite."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
TEST_DIR = Path(__file__).resolve().parent

TESTS = [
    "test_mem_tiers_and_grants.kova",
    "test_intern_pool.kova",
    "test_publication_and_builders.kova",
    "test_artifact_store_ksys1.kova",
]


def main() -> int:
    kova_bin = os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova")
    std_dir = os.environ.get("KOVA_STD_DIR", str(REPO_ROOT / "std"))
    rt_lib = os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a")

    failures = 0
    with tempfile.TemporaryDirectory(prefix="kova_sw1_") as tmpdir:
        canonical_tmp = os.path.realpath(tmpdir)
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
        env["KOVA_STD_DIR"] = std_dir
        env["KOVA_RT_LIB"] = rt_lib
        env["KOVA_TEST_TMPDIR"] = canonical_tmp

        for name in TESTS:
            path = TEST_DIR / name
            cmd = [kova_bin, "test", str(path)]
            print(f"=== Running {name} ===", flush=True)
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env, text=True)
            if proc.returncode != 0:
                print(f"FAIL: {name} exited with {proc.returncode}", flush=True)
                failures += 1
            else:
                print(f"PASS: {name}", flush=True)

    if failures:
        print(f"SW1 test suite failed: {failures}/{len(TESTS)} tests failed", flush=True)
        return 1
    print(f"SW1 test suite passed: {len(TESTS)}/{len(TESTS)} tests passed", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
