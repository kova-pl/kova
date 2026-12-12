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
import sys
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


def runtime_path(compiler: Path) -> Path | None:
    candidates = (compiler.parent, compiler.parent.parent, compiler.parent.parent / "lib")
    return next((path for path in candidates if (path / "libkeel_rt.a").is_file()), None)


def check_breadcrumb_ir(module: str) -> None:
    declaration = re.search(rf"^declare void {HOOK}\(i32\) #(\d+)$", module, re.M)
    attrs = re.search(rf"^attributes #{declaration[1]} = \{{ (.*) \}}$", module, re.M) if declaration else None
    if not attrs or not {"cold", "nounwind"} <= set(attrs[1].split()):
        raise RuntimeError("The LLVM breadcrumb hook must be cold and nounwind")
    for symbol in KERNELS:
        body = re.search(rf"^define [^\n]+@{symbol}\([^\n]+\{{\n(.*?)^}}", module, re.M | re.S)
        if not body or body[1].count(HOOK) != 1:
            raise RuntimeError(f"{symbol} must emit one LLVM breadcrumb call")
        profile = re.search(r"br i1 [^\n]+, !prof !(\d+)", body[1])
        weights = re.search(
            rf'^!{profile[1]} = !{{!"branch_weights", i32 (\d+), i32 (\d+)}}$', module, re.M
        ) if profile else None
        if not weights or int(weights[1]) <= int(weights[2]):
            raise RuntimeError(f"{symbol} must mark the successful edge likely")


CONDITIONALS = re.compile(r"b\.[a-z]+|cbn?z|tbn?z|j(?!mp)[a-z]+")
OVERFLOW_BRANCHES = {"b.vs", "b.vc", "jo", "jno"}
RETURN = {"ret", "retq"}
CALL = {"bl", "call", "callq"}
JUMP = {"b", "jmp", "jmpq"}


def branch_count(path: list[str], *, conditional_only: bool = False) -> int:
    opcodes = [instruction.split()[0] for instruction in path]
    return sum(
        CONDITIONALS.fullmatch(opcode) is not None or (not conditional_only and opcode in JUMP)
        for opcode in opcodes
    )


def native_ok_path(disassembly: str, symbol: str) -> tuple[list[str], int]:
    label = re.search(rf"^([0-9a-f]+) <_?{symbol}>:\s*$", disassembly, re.M)
    if label is None:
        raise RuntimeError(f"No linked native definition for {symbol}")
    body = re.split(r"^[0-9a-f]+ <[^>]+>:\s*$", disassembly[label.end():], maxsplit=1, flags=re.M)[0]
    instructions = {}
    for address, opcode, operands in re.findall(r"^\s*([0-9a-f]+):[ \t]+(\S+)[ \t]*(.*)$", body, re.M):
        code = re.split(r";|//", operands, maxsplit=1)[0].strip()
        instructions[int(address, 16)] = (opcode, code)
    pcs = list(instructions)
    successor = dict(zip(pcs, pcs[1:]))
    paths = []
    used_hook = set()
    returning_paths = 0
    step = symbol == KERNELS[0]

    def walk(pc: int, path: list[str], seen: set[int], checked: bool, error: bool) -> None:
        nonlocal returning_paths
        if pc in seen or pc not in instructions:
            raise RuntimeError(f"Unexpected control flow at {pc:#x} in {symbol}")
        opcode, operands = instructions[pc]
        seen = seen | {pc}
        conditional = CONDITIONALS.fullmatch(opcode) is not None
        if conditional or opcode in JUMP:
            target = re.search(r"(?:^|[ ,])(?:0x)?([0-9a-f]+)(?:\s+<[^>]+>)?$", operands)
            if not target:
                raise RuntimeError(f"Unresolved branch at {pc:#x} in {symbol}")
            prefix = (opcode + " " + operands[:target.start(1)].removesuffix("0x").rstrip(" ,")).rstrip()
            checked = checked or opcode in OVERFLOW_BRANCHES
            walk(int(target[1], 16), [*path, prefix + " [taken]"], seen, checked, error)
            if conditional:
                walk(successor[pc], [*path, prefix + " [fallthrough]"], seen, checked, error)
            return
        if opcode in CALL:
            callee = re.search(r"<_?([^>]+)>", operands)
            target_name = callee[1].removesuffix("@plt") if callee else operands
            if target_name == HOOK[1:]:
                used_hook.add(pc)
            if target_name == "keel_trap_with_kind":
                if seen & used_hook:
                    raise RuntimeError(f"{symbol} executes a breadcrumb on accounting overflow")
                return
            error = error or (step and target_name != HOOK[1:])
            operands = target_name
        path = [*path, (opcode + " " + operands).rstrip()]
        if opcode in RETURN:
            returning_paths += 1
            # The contended step calls sched_yield. The caller checks for
            # accounting overflow only after the Result success test.
            if (step and not error) or (not step and checked):
                paths.append(path)
            return
        walk(successor[pc], path, seen, checked, error)

    walk(int(label[1], 16), [], set(), False, False)
    if returning_paths < 2 or len(paths) != 1 or any(HOOK[1:] in insn for insn in paths[0]):
        raise RuntimeError(f"{symbol} must have distinct Ok and Err paths with the breadcrumb confined to Err")
    return paths[0], len(used_hook)


def measure_native(binaries: dict[str, Path], work: Path, objdump: str) -> dict:
    version = logged([objdump, "--version"], work, output=True)
    llvm = "LLVM" in version
    paths = {symbol: {} for symbol in KERNELS}
    for mode, binary in binaries.items():
        for symbol in KERNELS:
            name = "_" + symbol if sys.platform == "darwin" else symbol
            selector = f"--disassemble-symbols={name}" if llvm else f"--disassemble={name}"
            listing = logged([objdump, "-d", "--no-show-raw-insn", selector, binary], work, output=True)
            path, hooks = native_ok_path(listing, symbol)
            if hooks != int(mode == "default"):
                raise RuntimeError(f"{mode} {symbol} has {hooks} reachable native breadcrumb calls")
            paths[symbol][mode] = path

    report = {}
    for symbol, modes in paths.items():
        baseline, enabled = modes["off"], modes["default"]
        report[symbol] = {
            "off_instructions": len(baseline),
            "default_instructions": len(enabled),
            "extra_instructions": len(enabled) - len(baseline),
            "extra_branches": branch_count(enabled) - branch_count(baseline),
            "extra_conditional_branches": branch_count(enabled, conditional_only=True)
            - branch_count(baseline, conditional_only=True),
            "identical": enabled == baseline,
            "disassembly": modes,
        }
    return {
        "llvm_optimization_level": 2,
        "disassembler": f"{Path(objdump).name} ({version.splitlines()[0]})",
        "fast_path_extra_insns": sum(row["extra_instructions"] for row in report.values()),
        "instruction_parity": all(row["identical"] for row in report.values()),
        "ok_paths": report,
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
        and report["always_on_overhead_within_2pct"]
        and report["linux_oob_shm_recovery_contract"]
        and not any(report["idle_rss_drift_bytes"].values())
        and report["wasm_l0_bytes"] <= WASM_L0_MAX_BYTES
    )


def measure(compiler: Path, work: Path, args: argparse.Namespace) -> dict:
    base_env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"))
    for flag in ("KEEL_ERR_BREADCRUMBS", "KEEL_OBS_FLIGHT_RECORDER"):
        base_env.pop(flag, None)
    fixture = FIXTURES / "obs_p0_ok_path.kova"
    binaries = {}
    ir = work / "default.ll"
    logged([compiler, "check", fixture, "-O0", "--emit-llvm"], work, env=base_env, capture=ir)
    check_breadcrumb_ir(ir.read_text())
    for mode, env in (("off", dict(base_env, KEEL_ERR_BREADCRUMBS="0")), ("default", base_env)):
        binaries[mode] = work / mode
        logged([compiler, "build", fixture, "-O2", "-o", binaries[mode]], work, env=env)
    optimized = measure_native(binaries, work, args.objdump)

    wasm_source = FIXTURES / "obs_p0_wasm_l0.kova"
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
    runtime = runtime_path(compiler)
    local = recover(args.cc, recovery_dir, runtime)
    recovery = {local["platform"]: local}
    if args.linux_container:
        data = logged([
            "docker", "run", "--rm", "--network", "none", "-v", f"{ROOT}:/repo:ro",
            "-w", "/repo", args.linux_container, "python3", "benchmarks/b12_err_obs_overhead/p0_recovery.py",
            "--cc", args.linux_cc, "--runtime-dir", args.linux_runtime_dir,
        ], work, output=True)
        recovery["linux"] = json.loads(data)

    timing = measure_timing(binaries, work, args.runs, base_env)
    timing_status = "below_budget" if timing["always_on_overhead_within_2pct"] else "over_budget"
    report = {
        "fast_path_extra_insns": optimized["fast_path_extra_insns"],
        "instruction_parity": optimized["instruction_parity"],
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
    parser.add_argument("--objdump", default=os.getenv("OBJDUMP") or shutil.which("llvm-objdump") or "objdump",
                        help="native disassembler (LLVM or GNU objdump)")
    parser.add_argument("--runs", type=int, default=9, help="number of alternating timing pairs")
    parser.add_argument("--linux-container", help="also run the Linux recovery cases in this Docker image")
    parser.add_argument("--linux-cc", default="cc", help="C compiler inside --linux-container")
    parser.add_argument("--linux-runtime-dir", default="/repo/build",
                        help="built Linux runtime archives inside --linux-container")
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
