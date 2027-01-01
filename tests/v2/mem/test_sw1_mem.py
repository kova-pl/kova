#!/usr/bin/env python3
"""CTest runner for Compiler v2 SW1 MemManager & ArtifactStore test suite."""

import os
import shutil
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


def resolve_kova_bin() -> str:
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        return env_bin
    build_dir = os.environ.get("KOVA_BUILD_DIR")
    if build_dir:
        cand = Path(build_dir) / exe_name
        if cand.is_file():
            return str(cand)
    which_bin = shutil.which("kova")
    if which_bin:
        return which_bin
    repo_build = REPO_ROOT / "build" / exe_name
    if repo_build.is_file():
        return str(repo_build)
    print(
        "ERROR: Could not locate kova compiler binary. "
        "Set KOVA_BIN, set KOVA_BUILD_DIR, or ensure `kova` is on PATH.",
        file=sys.stderr,
    )
    sys.exit(2)


def resolve_rt_lib(kova_bin: str) -> str | None:
    env_rt = os.environ.get("KOVA_RT_LIB")
    if env_rt:
        return env_rt
    rt_name = "kova_rt.lib" if os.name == "nt" else "libkova_rt.a"
    build_dir = os.environ.get("KOVA_BUILD_DIR")
    if build_dir:
        cand = Path(build_dir) / rt_name
        if cand.is_file():
            return str(cand)
    beside = Path(kova_bin).resolve().parent / rt_name
    if beside.is_file():
        return str(beside)
    return None


def main() -> int:
    kova_bin = resolve_kova_bin()
    std_dir = os.environ.get("KOVA_STD_DIR", str(REPO_ROOT / "std"))
    rt_lib = resolve_rt_lib(kova_bin)

    failures = 0
    with tempfile.TemporaryDirectory(prefix="kova_sw1_") as tmpdir:
        canonical_tmp = os.path.realpath(tmpdir)
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
        env["KOVA_STD_DIR"] = std_dir
        if rt_lib:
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
