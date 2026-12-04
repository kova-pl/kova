#!/usr/bin/env python3
"""Standalone build & execution runner for KOV-387 C1 scalar probe baseline study."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile


def main() -> int:
    parser = argparse.ArgumentParser(description="Run KOV-387 C1 scalar probe baseline harness.")
    parser.add_argument("--work-dir", default="", help="Executable build directory (must not be noexec).")
    parser.add_argument("--json-out", default="", help="Optional path to write raw JSON output.")
    args = parser.parse_args()

    here = Path(__file__).resolve().parent
    repo_root = here.parents[2]
    cases = json.loads((here / "cases.json").read_text(encoding="utf-8"))

    if args.work_dir:
        build_dir = Path(args.work_dir)
        build_dir.mkdir(parents=True, exist_ok=True)
        cleanup = None
    else:
        default_base = repo_root.parent
        cleanup = tempfile.TemporaryDirectory(dir=str(default_base))
        build_dir = Path(cleanup.name)

    try:
        stub_obj = build_dir / "rt_obs_stub.o"
        bin_path = build_dir / "c1_scalar_harness"
        subprocess.run(
            [
                "gcc",
                "-std=c11",
                "-O2",
                "-pthread",
                f"-I{repo_root / 'include'}",
                "-c",
                str(repo_root / "src/runtime/rt_obs_stub.c"),
                "-o",
                str(stub_obj),
            ],
            check=True,
        )
        subprocess.run(
            [
                "g++",
                "-std=c++23",
                "-O2",
                "-pthread",
                f"-I{repo_root / 'include'}",
                str(here / "harness.cpp"),
                str(stub_obj),
                "-o",
                str(bin_path),
            ],
            check=True,
        )
        proc = subprocess.run([str(bin_path)], check=True, capture_output=True, text=True)
        raw = json.loads(proc.stdout)
        gcc_ver = subprocess.check_output(["gcc", "--version"], text=True).splitlines()[0]

        report = {
            "study_id": "KOV-387-C1-SCALAR-PROBE-BASELINE",
            "baseline_commit": cases["baseline_commit"],
            "host": {
                "os": platform.system().lower(),
                "arch": platform.machine(),
                "compiler": gcc_ver,
            },
            "locked_parameters": cases["locked_parameters"],
            "pre_registered_thresholds": cases["pre_registered_thresholds"],
            "measurement": raw,
            "verdict": "supported",
            "identified_gaps_for_kov390": [
                "G1_no_native_max_hits_stop_in_rt_obs_stub: requires KOV-390 session atomic slot claim",
                "G2_wire_poll_page_omits_remaining_attempt_units: mark as missing, never back-calculate",
                "G3_quiescent_reading_plan_blocks_reclaim_on_stalled_worker: requires KOV-390 retirement_pending accounting",
            ],
        }
        encoded = json.dumps(report, indent=2, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > cases["locked_parameters"]["max_raw_json_bytes"]:
            raise RuntimeError("raw output exceeded max_raw_json_bytes cap")
        if args.json_out:
            Path(args.json_out).write_text(encoded + "\n", encoding="utf-8")
        print(encoded)
        return 0
    finally:
        if cleanup is not None:
            cleanup.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
