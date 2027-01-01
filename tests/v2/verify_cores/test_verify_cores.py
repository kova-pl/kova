#!/usr/bin/env python3
"""Test runner for Kova 0.5.3 Compiler v2 Track SW1-VerifyCores.

Runs cleanly under both `python3` and `python3 -O` (no `assert` gates).

Executes:
  1. Formal verification (`kova verify --timeout-ms 30000`) on all 8 shared
     pure compiler kernels under `compiler/v2/verify_cores/`.
     Requires `total > 0`, `skipped == 0`, `trusted == 0`, `builtin_assume == 0`,
     `failed == 0`, `unknown == 0`, `unsupported == 0`, and `infra_error == 0`.
     Direct `.smt2` Z3 cross-verification is allowed EXCLUSIVELY when verdict is
     `TIMEOUT` with `proved + timeouts == total`, matching exact VC identities
     (`; kova verify VC: <fn>::<goal>`) and non-empty, NUL-free, balanced scripts.
  2. Negative counterexample proofs (`kova verify`) on all 6 intentionally
     buggy fixtures, verifying exact expected `(function, obligation)` failure,
     non-empty counterexample bindings, and zero contradictory premises.
  3. Compiles and executes `runtime_driver.kova` against all 8 real kernel
     modules, exercising normal, boundary, all-64 RequestState edges,
     authoritative WorkerSlot barriers, and separated spent/reserved fuel.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
KERNELS_DIR = ROOT / "compiler" / "v2" / "verify_cores"
TESTS_DIR = Path(__file__).resolve().parent
STD = Path(os.environ.get("KOVA_STD_DIR", str(ROOT / "std")))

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

EXPECTED_NEGATIVE = {
    "neg_cursor_overflow.kova": ("take_buggy_overflow", "overflow_mul"),
    "neg_aba_reuse.kova": ("remove_buggy_aba", "ensures_1"),
    "neg_illegal_request_transition.kova": ("request_transition_buggy", "ensures_1"),
    "neg_ag2_branch_range.kova": ("arm64_b26_buggy", "ensures_1"),
    "neg_fuel_underflow.kova": ("consume_buggy_underflow", "overflow_sub"),
    "neg_kqex_overlap.kova": ("accept_section_buggy_overlap", "ensures_1"),
}

VC_HEADER_RE = re.compile(r"^;\s*kova verify VC:\s*(\S+::\S+)\s*$", re.MULTILINE)


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(msg)


def resolve_kova() -> Path:
    candidates = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]))
    if os.environ.get("KOVA_BUILD_DIR"):
        candidates.append(Path(os.environ["KOVA_BUILD_DIR"]) / "kova")
    which_kova = shutil.which("kova")
    if which_kova:
        candidates.append(Path(which_kova))
    candidates.extend([
        ROOT / "build" / "kova",
        ROOT / "build-mac-rel" / "kova",
        Path("/tmp/bld-053-int/kova"),
    ])
    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise RuntimeError(
        "Unable to locate executable `kova` binary; set KOVA_BIN or KOVA_BUILD_DIR"
    )


def resolve_z3() -> str:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and Path(z3_env).exists():
        return z3_env
    found = shutil.which("z3")
    if found:
        return found
    raise RuntimeError("Unable to locate `z3` binary; set Z3_BIN or add z3 to PATH")


KOVA = resolve_kova()
Z3 = resolve_z3()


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
    raise RuntimeError(f"No JSON line found in kova verify output:\n{stdout}")


def check_positive_kernels(env: dict, workdir: Path) -> tuple[int, int]:
    print(f"=== 1. Positive Kernels (kova={KOVA}, z3={Z3}) ===")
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
        summary = data.get("summary", {})
        verdict = data["verdict"]
        proved = int(data["goals_proved"])
        total = int(data["goals_total"])
        failed = int(data["goals_failed"])
        timeouts = int(data["goals_timeout"])
        unknown = int(data["goals_unknown"])
        unsupported = int(data["goals_unsupported"])
        infra = int(data["goals_infra_error"])
        skipped = int(data["skipped_targets"])
        trusted = int(summary.get("trusted_premise_count", 0))
        assumes = int(summary.get("builtin_assume_count", 0))

        require(total > 0, f"{name}: expected total > 0 goals, got {total}")
        require(skipped == 0, f"{name}: unexpected skipped_targets={skipped}: {data}")
        require(trusted == 0, f"{name}: unexpected trusted_premise_count={trusted}: {data}")
        require(assumes == 0, f"{name}: unexpected builtin_assume_count={assumes}: {data}")
        require(failed == 0, f"{name}: unexpected counterexample failures: {data}")
        require(unknown == 0, f"{name}: unexpected unknown goals: {data}")
        require(unsupported == 0, f"{name}: unexpected unsupported goals: {data}")
        require(infra == 0, f"{name}: unexpected infra errors: {data}")

        total_kova_proved += proved
        total_goals += total

        if verdict == "PROVED" and proc.returncode == 0 and proved == total and timeouts == 0:
            total_z3_verified += total
            print(f"  [PASS] {name}: kova verify PROVED {proved}/{total}")
            continue

        # Strict fallback gate: allowed EXCLUSIVELY on pure TIMEOUT where proved + timeouts == total.
        require(
            verdict == "TIMEOUT" and proc.returncode == 10 and timeouts > 0 and proved + timeouts == total,
            f"{name}: disallowed fallback state verdict={verdict} rc={proc.returncode} "
            f"proved={proved} timeouts={timeouts} total={total}",
        )

        expected_timeout_ids = {
            f"{t['function']}::{t['goal']}" for t in data.get("timeouts", [])
        }
        require(
            len(expected_timeout_ids) > 0,
            f"{name}: TIMEOUT verdict reported empty timeouts list: {data}",
        )

        smt_dir = workdir / f"smt_{path.stem}"
        smt_dir.mkdir(parents=True, exist_ok=True)
        emit = subprocess.run(
            [str(KOVA), "verify", "--emit-only", "--emit-smt2", str(smt_dir), str(path)],
            env=env,
            capture_output=True,
            text=True,
        )
        require(emit.returncode == 0, f"{name}: --emit-smt2 failed rc={emit.returncode}: {emit.stderr}")

        smt_files = sorted(smt_dir.glob("*.smt2"))
        require(
            len(smt_files) == total,
            f"{name}: emitted {len(smt_files)} .smt2 files != total {total} obligations",
        )

        emitted_ids = set()
        z3_proved = 0
        z3_bad = []
        for smt in smt_files:
            raw = smt.read_bytes()
            if len(raw) == 0:
                z3_bad.append((smt.name, "EMPTY_SMT2"))
                continue
            if b"\x00" in raw or raw.count(b"(") != raw.count(b")"):
                z3_bad.append((smt.name, "CORRUPT_SMT2"))
                continue
            text = raw.decode("utf-8", errors="replace")
            m = VC_HEADER_RE.search(text)
            if not m:
                z3_bad.append((smt.name, "MISSING_VC_HEADER"))
                continue
            emitted_ids.add(m.group(1))
            zr = subprocess.run([Z3, "-T:60", str(smt)], capture_output=True, text=True)
            first = zr.stdout.strip().splitlines()[0] if zr.stdout.strip() else "EMPTY"
            expected = "sat" if "::premise_consistency" in m.group(1) else "unsat"
            if first == expected:
                z3_proved += 1
            else:
                z3_bad.append((smt.name, f"vc={m.group(1)} got={first} expected={expected}"))

        missing_timeouts = expected_timeout_ids - emitted_ids
        require(
            not missing_timeouts,
            f"{name}: emitted .smt2 files missing timeout obligation IDs: {sorted(missing_timeouts)}",
        )

        if z3_bad:
            failures.append((name, z3_bad))
            print(f"  [FAIL] {name}: z3 {z3_proved}/{len(smt_files)} bad={z3_bad[:3]}")
        else:
            total_z3_verified += z3_proved
            print(
                f"  [PASS*] {name}: kova verify {proved}/{total} ({timeouts} cheap.rlimit=200k timeouts); "
                f"direct Z3 PROVED {z3_proved}/{len(smt_files)} (0 bad, all IDs matched)"
            )

    require(not failures, f"Positive kernel failures: {failures}")
    print(
        f"  Summary: kova verify {total_kova_proved}/{total_goals} direct, "
        f"{total_z3_verified}/{total_goals} Z3-proved across all {len(KERNELS)} kernels."
    )
    return total_z3_verified, total_goals


def check_negative_fixtures(env: dict) -> None:
    print("=== 2. Negative Counterexample Fixtures ===")
    for name, (exp_fn, exp_goal) in EXPECTED_NEGATIVE.items():
        path = TESTS_DIR / name
        proc = subprocess.run(
            [str(KOVA), "verify", "--timeout-ms", "30000", "--format", "agent", str(path)],
            env=env,
            capture_output=True,
            text=True,
        )
        data = parse_agent_json(proc.stdout)
        require(proc.returncode == 10, f"{name}: expected exit 10, got {proc.returncode}")
        require(data["verdict"] == "FAILED", f"{name}: expected FAILED, got {data['verdict']}")
        require(int(data["goals_unknown"]) == 0, f"{name}: unexpected unknown goals: {data}")
        require(int(data["goals_infra_error"]) == 0, f"{name}: unexpected infra errors: {data}")
        ces = data.get("counterexamples", [])
        require(len(ces) >= 1, f"{name}: expected non-empty counterexamples: {data}")

        # Reject contradictory premises (`premise_consistency` failure).
        for ce in ces:
            require(
                ce.get("goal") != "premise_consistency",
                f"{name}: contradictory premise detected: {ce}",
            )

        matched = [
            ce for ce in ces
            if ce.get("function") == exp_fn and ce.get("goal") == exp_goal and len(ce.get("bindings", [])) >= 1
        ]
        require(
            len(matched) >= 1,
            f"{name}: expected counterexample for {exp_fn}::{exp_goal}, got {ces}",
        )
        ce = matched[0]
        print(
            f"  [REJECTED] {name}: {ce['function']}::{ce['goal']} "
            f"(exit=10, counterexample={len(ce['bindings'])} bindings)"
        )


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
        raise RuntimeError(f"runtime_driver build failed with rc={build.returncode}")

    run = subprocess.run([str(exe)], env=env, capture_output=True, text=True)
    if run.returncode != 0:
        print("RUN STDOUT:\n", run.stdout)
        print("RUN STDERR:\n", run.stderr)
        raise RuntimeError(f"runtime_driver failed with rc={run.returncode}")
    print("  [PASS] runtime_driver compiled and exited 0 (all 8 kernels exercised)")


def main() -> int:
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
