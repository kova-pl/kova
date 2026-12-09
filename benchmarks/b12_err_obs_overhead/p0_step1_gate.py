#!/usr/bin/env python3
"""Measure Step 1 observation costs and postmortem recovery (KOV-1322)."""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import select
import shutil
import statistics
import subprocess
import tempfile
import time

from p0_recovery import ROOT, linux_recovery_passed, log_tail, logged, recover

WASM_L0_MAX_BYTES = 8192
MAX_DEFAULT_OBS_OVERHEAD_PCT = 2.0
FIXTURES = ROOT / "tests/conformance"
HOOK = "@keel_obs_record_err_propagation"
KERNELS = ("keel_fn_p0_step", "keel_fn_p0_ok_path")


def compiler_path(argument: str | None) -> Path:
    configured = argument or os.getenv("KOVA") or os.getenv("KEEL_BIN")
    if configured:
        path = Path(shutil.which(configured) or configured).resolve()
    else:
        path = ROOT / "build/dev-046/kova"
    if not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError(f"Stage-1 compiler unavailable at {path}; supply --compiler")
    return path


def llvm_ok_path(module: str, symbol: str) -> tuple[list[str], int]:
    function = re.search(rf"^define [^\n]+@{symbol}\([^\n]+\{{\n(.*?)^}}", module, re.M | re.S)
    if function is None:
        raise RuntimeError(f"No LLVM definition for {symbol}")
    body = function[1]
    blocks: dict[str, list[str]] = {"entry": []}
    block = blocks["entry"]
    for source_line in body.splitlines():
        line = source_line.split(";", 1)[0].strip()
        if not line:
            continue
        if line.endswith(":"):
            block = []
            blocks[line[:-1]] = block
        else:
            line = re.sub(r", ![\w.]+ !\d+", "", line)
            block.append(re.sub(r" #\d+$", "", line))

    # Both fixture conditionals take the true edge on Ok. Follow every
    # continuation to the return, including the entry and its stack setup.
    path: list[str] = []
    label = "entry"
    traversed = set()
    while label not in traversed:
        traversed.add(label)
        instructions = blocks[label]
        path.extend(instructions)
        end = instructions[-1]
        if end.startswith("ret "):
            break
        branch = re.fullmatch(r"br (?:i1 [^,]+, )?label %([\w.]+)(?:, label %[\w.]+)?", end)
        if branch is None:
            raise RuntimeError(f"Unexpected LLVM terminator on {symbol}'s Ok path: {end}")
        label = branch[1]
    else:
        raise RuntimeError(f"Unexpected loop in {symbol}'s Ok path")

    if any(HOOK in insn for insn in path):
        raise RuntimeError(f"{symbol} executes the breadcrumb hook on Ok")
    if not any(re.search(r"\bi1 true, (?:i64 )?0\b", insn) for insn in path):
        raise RuntimeError(f"{symbol}'s selected path did not construct an Ok result")
    names: dict[str, int] = {}
    normalized = [re.sub(r"%[\w.$-]+", lambda m: f"%{names.setdefault(m[0], len(names))}", insn) for insn in path]
    return normalized, body.count(HOOK)


def measure_structure(off_ir: str, default_ir: str, level: int) -> dict:
    paths = {}
    for symbol in KERNELS:
        baseline, baseline_hooks = llvm_ok_path(off_ir, symbol)
        enabled, default_hooks = llvm_ok_path(default_ir, symbol)
        if baseline_hooks != 0 or default_hooks != 1:
            raise RuntimeError(f"{symbol} did not emit exactly one cold call in the default configuration")
        paths[symbol] = {
            "off_instructions": len(baseline),
            "default_instructions": len(enabled),
            "extra_instructions": len(enabled) - len(baseline),
            "extra_conditional_branches": sum(insn.startswith("br i1 ") for insn in enabled)
            - sum(insn.startswith("br i1 ") for insn in baseline),
            "identical": enabled == baseline,
        }
    return {
        "llvm_optimization_level": level,
        "fast_path_extra_insns": sum(row["extra_instructions"] for row in paths.values()),
        "instruction_parity": all(row["identical"] for row in paths.values()),
        "ok_paths": paths,
    }


def sample_idle(binary: Path, work: Path, env: dict[str, str]) -> list[int]:
    stderr = work / "idle.log"
    with stderr.open("w") as err, subprocess.Popen(
        [binary, "idle"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, env=env
    ) as child:
        try:
            if not select.select([child.stdout], [], [], 10)[0] or child.stdout.readline() != b"1\n":
                raise RuntimeError(f"Idle subprocess did not reach its wait state\n{log_tail(stderr)}")
            time.sleep(0.2)
            rss = []
            for _ in range(6):
                kib = subprocess.check_output(["ps", "-o", "rss=", "-p", str(child.pid)], text=True)
                rss.append(int(kib) * 1024)
                time.sleep(0.2)
            child.communicate(input=b"\n", timeout=5)
            if child.returncode != 0:
                raise RuntimeError(f"Idle subprocess failed\n{log_tail(stderr)}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    return rss


def measure_timing(binaries: dict[str, Path], work: Path, repetitions: int, env: dict[str, str]) -> dict:
    def timed(path: Path) -> int:
        before = time.perf_counter_ns()
        logged([path], work, timeout=60, env=env)
        return time.perf_counter_ns() - before

    for binary in binaries.values():
        timed(binary)
    samples = []
    for index in range(repetitions):
        order = ("off", "default") if index % 2 == 0 else ("default", "off")
        samples.append({key: timed(binaries[key]) for key in order})
    off = statistics.median(row["off"] for row in samples)
    default = statistics.median(row["default"] for row in samples)
    overhead = statistics.median(
        Fraction(100 * (row["default"] - row["off"]), row["off"]) for row in samples
    )
    rss = {mode: sample_idle(path, work, env) for mode, path in binaries.items()}
    return {
        "pairs": repetitions,
        "median_ms": {"off": off / 1_000_000, "default": default / 1_000_000},
        "always_on_overhead_pct": float(overhead),
        "overhead_budget_pct": MAX_DEFAULT_OBS_OVERHEAD_PCT,
        "always_on_overhead_within_2pct": overhead < MAX_DEFAULT_OBS_OVERHEAD_PCT,
        "idle_rss_samples_bytes": rss,
        "idle_rss_drift_bytes": {mode: max(values) - min(values) for mode, values in rss.items()},
    }


def gates_pass(report: dict) -> bool:
    return (
        report["instruction_parity"]
        and report["optimized"]["instruction_parity"]
        and report["always_on_overhead_within_2pct"]
        and report["linux_oob_shm_recovery_contract"]
        and not any(report["idle_rss_drift_bytes"].values())
        and report["wasm_l0_bytes"] <= WASM_L0_MAX_BYTES
    )


def measure(compiler: Path, work: Path, args: argparse.Namespace) -> dict:
    base_env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"))
    for flag in ("KEEL_ERR_BREADCRUMBS", "KEEL_OBS_FLIGHT_RECORDER"):
        base_env.pop(flag, None)
    fixture = FIXTURES / "obs_p0_ok_path.keel"
    modules = {0: {}, 2: {}}
    binaries = {}
    for mode, env in (("off", dict(base_env, KEEL_ERR_BREADCRUMBS="0")), ("default", base_env)):
        ir = work / f"{mode}.ll"
        logged([compiler, "check", fixture, "-O0", "--emit-llvm"], work, env=env, capture=ir)
        modules[0][mode] = ir.read_text()
        binaries[mode] = work / mode
        logged([compiler, "build", fixture, "-O2", "--emit-llvm", "-o", binaries[mode]], work, env=env, capture=ir)
        modules[2][mode] = ir.read_text()
    structure = measure_structure(modules[0]["off"], modules[0]["default"], 0)
    optimized = measure_structure(modules[2]["off"], modules[2]["default"], 2)

    wasm_source = FIXTURES / "obs_p0_wasm_l0.keel"
    target = "--target=wasm32-wasip2"
    wasm_ir = work / "l0.ll"
    logged([compiler, "check", wasm_source, target, "-O0", "--emit-llvm"], work, env=base_env, capture=wasm_ir)
    if HOOK in wasm_ir.read_text():
        raise RuntimeError("Wasm L0 lowering emitted an error breadcrumb hook")
    wasm = work / "l0.wasm"
    logged([compiler, "build", wasm_source, target, "-Oz", "--wasm-chunks=single", "-o", wasm], work, env=base_env)
    logged([args.node, "-e", """
        const {readFileSync} = require("node:fs");
        const wasm = new WebAssembly.Module(readFileSync(process.argv[1]));
        const {exports} = new WebAssembly.Instance(wasm);
        require("node:assert/strict").equal(exports.keel_fn_main(), 0n);
    """, wasm], work)
    wasm_bytes = wasm.stat().st_size

    recovery_dir = work / "recovery-tests"
    recovery_dir.mkdir()
    local = recover(args.cc, recovery_dir)
    recovery = {local["platform"]: local}
    if args.linux_container:
        data = logged([
            "docker", "run", "--rm", "--network", "none", "-v", f"{ROOT}:/repo:ro",
            "-w", "/repo", args.linux_container, "python3", "benchmarks/b12_err_obs_overhead/p0_recovery.py",
            "--cc", args.linux_cc,
        ], work, output=True)
        recovery["linux"] = json.loads(data)

    timing = measure_timing(binaries, work, args.runs, base_env)
    timing_status = "below_budget" if timing["always_on_overhead_within_2pct"] else "over_budget"
    report = {
        **structure,
        "optimized": optimized,
        **timing,
        "wasm_l0_bytes": wasm_bytes,
        "wasm_l0_budget_bytes": WASM_L0_MAX_BYTES,
        "wasm_l0_task_envelope_present": False,
        "timing_status": timing_status,
        "oob_recovery": recovery,
        "linux_oob_shm_recovery_contract": linux_recovery_passed(recovery.get("linux", {})),
    }
    return dict(report, passed=gates_pass(report))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--measure", action="store_true", help="run the empirical gates (the default)")
    parser.add_argument("--compiler", help="path to the Stage-1 compiler and adjacent runtime archives")
    parser.add_argument("--cc", default=os.getenv("CC", "cc"))
    parser.add_argument("--node", default=os.getenv("NODE", "node"))
    parser.add_argument("--runs", type=int, default=9, help="number of alternating timing pairs")
    parser.add_argument("--linux-container", help="also run the Linux recovery cases in this Docker image")
    parser.add_argument("--linux-cc", default="cc", help="C compiler inside --linux-container")
    parser.add_argument("--receipt", type=Path, help="write the JSON report to this path")
    args = parser.parse_args()
    if args.runs < 5:
        parser.error("--runs requires at least five pairs")
    with tempfile.TemporaryDirectory(prefix="kova-p0-step1-") as directory:
        report = measure(compiler_path(args.compiler), Path(directory), args)
    receipt = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.receipt:
        args.receipt.write_text(receipt)
    print(receipt, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
