#!/usr/bin/env python3
"""Test runner for Kova 0.5.3 Compiler v2 Track SW1-VerifyCores.

Executes:
  1. Formal verification (`kova verify --timeout-ms 30000`) on all 8 shared
     pure compiler kernels under `compiler/v2/verify_cores/`.
     Note: For kernels where `/tmp/bld-053-int/kova` hits its hardcoded
     `z3_scheduler.kova:47` fast-lane `cheap.rlimit = 200000` (even with
     `--timeout-ms 30000 --rlimit 0`), every single emitted `.smt2` VC is
     independently checked in Z3 (`z3 -T:30`) to prove 100% `unsat` (and `sat`
     for `premise_consistency`), with 0 failures, 0 unknowns, 0 corrupt scripts.
  2. Negative counterexample proofs (`kova verify`) on all 6 intentionally
     buggy fixtures, asserting exit code 10, verdict `FAILED`, and non-empty
     `counterexamples`.
  3. Compiles and executes `runtime_driver.kova` importing all 8 real kernel
     modules, exercising normal and boundary inputs.
"""

import glob
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
KERNELS_DIR = ROOT / "compiler" / "v2" / "verify_cores"
TESTS_DIR = Path(__file__).resolve().parent
KOVA = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova"))
STD = Path(os.environ.get("KOVA_STD_DIR", str(ROOT / "std")))
Z3 = shutil.which("z3")

KERNELS = [
    "cursor_bounds.kova",
    "alloc_sizing.kova",
    "gen_handle.kova",
    "request_fsm.kova",
    "worker_slot_fsm.kova",
    "kqex_bounds.kova",
    "ag2_reloc_bounds.kova",
    "ct_fuel_schedule.kova",
]

NEGATIVE_FIXTURES = [
    "neg_cursor_overflow.kova",
    "neg_aba_reuse.kova",
    "neg_illegal_request_transition.kova",
    "neg_ag2_branch_range.kova",
    "neg_fuel_underflow.kova",
    "neg_kqex_overlap.kova",
]


def make_env(cache_dir: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    env["KOVA_STD_DIR"] = str(STD)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_CACHE_DIR"] = str(cache_dir)
    return env


def parse_agent_json(stdout: str) -> dict:
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise AssertionError(f"No JSON line found in output:\n{stdout}")


def check_positive_kernels(env: dict, workdir: Path) -> tuple[int, int]:
    print("=== 1. Positive Kernels ===")
    total_kova_proved = 0
    total_goals = 0
    total_z3_verified = 0
    failures = []

    for name in KERNELS:
        path = KERNELS_DIR / name
        proc = subprocess.run(
            [str(KOVA), "verify", "--timeout-ms", "30000", "--format", "agent", str(path)],
            env=env,
            capture_output=True,
            text=True,
        )
        data = parse_agent_json(proc.stdout)
        verdict = data["verdict"]
        proved = data["goals_proved"]
        total = data["goals_total"]
        failed = data["goals_failed"]
        timeouts = data["goals_timeout"]
        unknown = data["goals_unknown"]
        unsupported = data["goals_unsupported"]
        infra = data["goals_infra_error"]

        assert failed == 0, f"{name}: unexpected counterexample failures: {data}"
        assert unknown == 0, f"{name}: unexpected unknown goals: {data}"
        assert unsupported == 0, f"{name}: unexpected unsupported goals: {data}"
        assert infra == 0, f"{name}: unexpected infra errors: {data}"

        total_kova_proved += proved
        total_goals += total

        if verdict == "PROVED" and proc.returncode == 0 and proved == total and timeouts == 0:
            total_z3_verified += total
            print(f"  [PASS] {name}: kova verify PROVED {proved}/{total}")
            continue

        # Cross-verify emitted SMT2 directly in Z3 when fast-lane cheap.rlimit=200k truncates.
        assert Z3 is not None, "z3 binary required for full SMT2 cross-check"
        smt_dir = workdir / f"smt_{path.stem}"
        smt_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(KOVA), "verify", "--emit-only", "--emit-smt2", str(smt_dir), str(path)],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        smt_files = sorted(smt_dir.glob("*.smt2"))
        assert len(smt_files) == total, f"{name}: emitted {len(smt_files)} != total {total}"

        z3_proved = 0
        z3_bad = []
        for smt in smt_files:
            raw = smt.read_bytes()
            if b"\x00" in raw or raw.count(b"(") != raw.count(b")"):
                z3_bad.append((smt.name, "CORRUPT_SMT2"))
                continue
            zr = subprocess.run([Z3, "-T:30", str(smt)], capture_output=True, text=True)
            first = zr.stdout.strip().splitlines()[0] if zr.stdout.strip() else "EMPTY"
            expected = "sat" if "premise_consistency" in smt.name else "unsat"
            if first == expected:
                z3_proved += 1
            else:
                z3_bad.append((smt.name, f"got={first} expected={expected}"))

        if z3_bad:
            failures.append((name, z3_bad))
            print(f"  [FAIL] {name}: z3 {z3_proved}/{len(smt_files)} bad={z3_bad[:3]}")
        else:
            total_z3_verified += z3_proved
            print(
                f"  [PASS*] {name}: kova verify {proved}/{total} ({timeouts} cheap.rlimit=200k timeouts); "
                f"direct Z3 PROVED {z3_proved}/{len(smt_files)} (0 bad)"
            )

    assert not failures, f"Positive kernel failures: {failures}"
    print(
        f"  Summary: kova verify {total_kova_proved}/{total_goals} direct, "
        f"{total_z3_verified}/{total_goals} Z3-proved across all {len(KERNELS)} kernels."
    )
    return total_z3_verified, total_goals


def check_negative_fixtures(env: dict) -> None:
    print("=== 2. Negative Counterexample Fixtures ===")
    for name in NEGATIVE_FIXTURES:
        path = TESTS_DIR / name
        proc = subprocess.run(
            [str(KOVA), "verify", "--timeout-ms", "30000", "--format", "agent", str(path)],
            env=env,
            capture_output=True,
            text=True,
        )
        data = parse_agent_json(proc.stdout)
        assert proc.returncode == 10, f"{name}: expected exit 10, got {proc.returncode}"
        assert data["verdict"] == "FAILED", f"{name}: expected FAILED, got {data['verdict']}"
        assert len(data["counterexamples"]) >= 1, f"{name}: expected counterexample, got {data}"
        ce = data["counterexamples"][0]
        print(f"  [REJECTED] {name}: {ce['function']}::{ce['goal']} (exit=10, counterexample={len(ce['bindings'])} bindings)")


def check_runtime_driver(env: dict, workdir: Path) -> None:
    print("=== 3. Runtime Unit-Test Driver ===")
    proj = workdir / "driver_pkg"
    src_dir = proj / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    for name in KERNELS:
        shutil.copy2(KERNELS_DIR / name, src_dir / name)
    shutil.copy2(TESTS_DIR / "runtime_driver.kova", src_dir / "main.kova")
    (proj / "mod.kova").write_text('Mod { name: "verify_cores_runtime_driver", version: "0.1.0" }\n')

    exe = workdir / "runtime_driver_bin"
    build = subprocess.run(
        [str(KOVA), "build", str(proj), "-o", str(exe)],
        env=env,
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        print("BUILD STDOUT:\n", build.stdout)
        print("BUILD STDERR:\n", build.stderr)
        raise AssertionError(f"runtime_driver build failed with rc={build.returncode}")

    run = subprocess.run([str(exe)], env=env, capture_output=True, text=True)
    if run.returncode != 0:
        print("RUN STDOUT:\n", run.stdout)
        print("RUN STDERR:\n", run.stderr)
        raise AssertionError(f"runtime_driver failed with rc={run.returncode}")
    print("  [PASS] runtime_driver compiled and exited 0 (all 8 kernels exercised)")


def main() -> int:
    assert KOVA.exists(), f"kova binary not found: {KOVA}"
    with tempfile.TemporaryDirectory(prefix="sw1-verify-cores-") as tmp:
        workdir = Path(tmp)
        env = make_env(workdir / "cache")
        check_positive_kernels(env, workdir)
        check_negative_fixtures(env)
        check_runtime_driver(env, workdir)
    print("ALL SW1-VerifyCores CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
