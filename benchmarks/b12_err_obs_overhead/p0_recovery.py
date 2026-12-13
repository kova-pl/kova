#!/usr/bin/env python3
"""Run the Step 1 recovery subprocesses against the runtime wire format."""

from __future__ import annotations

import argparse
from collections import deque
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]


def log_tail(path: Path) -> str:
    with path.open(errors="replace") as log:
        return "".join(deque(log, maxlen=80))


def logged(
    command, work: Path, *, expected=0, output=False, env=None, timeout=120, capture: Path | None = None
):
    stdout = capture or work / "stdout.log"
    stderr = work / "stderr.log"
    with stdout.open("w") as out, stderr.open("w") as err:
        result = subprocess.run(command, cwd=ROOT, stdout=out, stderr=err, env=env, timeout=timeout)
    if result.returncode != expected:
        raise RuntimeError(
            f"{command[0]} returned {result.returncode}, expected {expected}\n"
            f"{log_tail(stdout)}\n{log_tail(stderr)}"
        )
    return stdout.read_text() if output else None


def linux_recovery_passed(report: dict) -> bool:
    return (
        report.get("platform") == "linux"
        and report.get("abort", {}).get("fatal") == "SIGABRT"
        and report.get("overflow", {}).get("fatal") == "ArithmeticOverflow"
        and report.get("spin", {}).get("classification") in ("reactor_stall_over_5ms", "host_cpu_throttled")
        and report.get("enospc", {}).get("recovery_class") == "running_snapshot"
    )


def linux_runtime_archives(runtime: Path) -> list[Path]:
    required = ("libkeel_rt_compact.a", "libkeel_rt.a", "libkeel_crypto_rt.a")
    archives = [runtime / name for name in required]
    for archive in archives:
        if not archive.is_file():
            raise FileNotFoundError(f"Linux recovery requires the native runtime archive {archive}")
    core = runtime / "libkova_rt_core.a"
    if core.is_file():
        archives.insert(2, core)
    return archives


def recover(cc: str, work: Path, runtime_dir: Path | None = None) -> dict:
    linux = sys.platform == "linux"
    if not linux and sys.platform != "darwin":
        raise RuntimeError("P0 recovery requires a Linux or macOS host")
    binary = work / "recovery"
    source = ROOT / "tests/conformance/obs_p0_recovery.c"
    inputs = []
    if linux:
        runtime = runtime_dir or ROOT / "build"
        archives = linux_runtime_archives(runtime)
        inputs = ["-pthread", "-Wl,--gc-sections,--start-group", *archives, "-Wl,--end-group", "-ldl", "-lm"]
    logged([cc, "-O2", "-I", ROOT / "runtime/abi/include", source, *inputs, "-o", binary], work)

    def flight_path(directory: Path) -> Path:
        paths = list(directory.glob("kova/*/flight-*.shm"))
        if len(paths) != 1:
            raise RuntimeError(f"Expected one Linux flight recording, found {len(paths)}")
        return paths[0]

    report = {"platform": sys.platform, "reader": "PROT_READ MAP_SHARED"}
    reader_env = dict(os.environ, KEEL_OBS_FLIGHT_RECORDER="0")
    for mode, exit_code in (("abort", -signal.SIGABRT), ("overflow", 101)):
        directory = work / mode
        directory.mkdir(mode=0o700)
        path = directory / "portable.shm"
        env = dict(os.environ, KEEL_OBS_FLIGHT_RECORDER="1", XDG_RUNTIME_DIR=str(directory))
        logged([binary, mode, path, directory], work, expected=exit_code, env=env, timeout=15)
        path = flight_path(directory) if linux else path
        report[mode] = json.loads(logged([binary, "read", path, mode], work, output=True, env=reader_env))
        report[mode]["exit_code"] = exit_code

    if linux:
        directory = work / "spin"
        directory.mkdir(mode=0o700)
        env = dict(os.environ, KEEL_OBS_FLIGHT_RECORDER="1", XDG_RUNTIME_DIR=str(directory))
        spin_log = work / "spin.log"
        with spin_log.open("w") as err, subprocess.Popen(
            [binary, "spin", "-", directory], stdout=subprocess.PIPE, stderr=err, env=env
        ) as process:
            try:
                if not select.select([process.stdout], [], [], 10)[0] or process.stdout.readline() != b"READY\n":
                    raise RuntimeError(f"Spin subprocess did not reach its fault site\n{log_tail(spin_log)}")
                path = flight_path(directory)
                deadline = time.monotonic() + 10
                while True:
                    result = subprocess.run(
                        [binary, "read", path, "spin"], capture_output=True, env=reader_env, timeout=5
                    )
                    if result.returncode == 0:
                        report["spin"] = json.loads(result.stdout)
                        break
                    if result.returncode != 75 or time.monotonic() >= deadline:
                        raise RuntimeError(f"Unable to read a watchdog classification: {result.stderr!r}")
                    time.sleep(0.02)
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

        directory = work / "enospc"
        directory.mkdir(mode=0o700)
        report["enospc"] = json.loads(logged(
            [binary, "enospc", directory / "failed.shm", directory], work, output=True, env=reader_env
        ))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cc", default=os.environ.get("CC", "cc"))
    parser.add_argument("--runtime-dir", type=Path, help="directory with the built Linux runtime archives")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="kova-p0-recovery-") as directory:
        print(json.dumps(recover(args.cc, Path(directory), args.runtime_dir), sort_keys=True))
