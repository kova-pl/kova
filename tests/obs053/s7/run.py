#!/usr/bin/env python3
"""End-to-end verification suite for Kova 0.5.3 OBS-S7 (RFC §19–§22 & §30).

Exercises ALL 21 required §30 cases against a real Stage-1 compiler build,
including real concrete SUT execution (`WakeReplayAdapter` -> exported
`kova_replay_wake_decision_v1`), real Z3 live PCO proof lowering, transactional
quarantine generations, warm-cache invalidation, fail-closed invalid store
handling, and direct binary CBPIR + LLVM IR inspection proving actual runtime
check restoration.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]

CBPIR_MAGIC = 0x52504243
CBPIR_SEC_STRTAB = 1
CBPIR_SEC_SYMTAB = 2
CBPIR_SEC_FUNCDECLTAB = 7
CBPIR_SEC_PODTAB = 8
CBPIR_SEC_INSTTAB = 10

CBPIR_OP_ADD = 7
CBPIR_OP_SUB = 8
CBPIR_OP_MUL = 9
CBPIR_OP_NEG = 40
CBPIR_OP_ARRAY_GET = 75
CBPIR_OP_SLICE_INDEX = 81
CBPIR_FLAG_NO_OVERFLOW = 1 << 9
CBPIR_FLAG_INBOUNDS = 1 << 10

BUILD_ID_A = "0102030405060708090a0b0c0d0e0f10"
BUILD_ID_B = "1112131415161718191a1b1c1d1e1f20"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_cmd(
    args: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env["KOVA_SOURCE_ROOT"] = str(ROOT)
    merged_env["KOVA_STD_DIR"] = str(ROOT / "std")
    if env:
        merged_env.update(env)
    return subprocess.run(
        args,
        cwd=cwd,
        env=merged_env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


def parse_cbpir_ops(blob: bytes) -> dict[str, list[dict[str, int]]]:
    """Decode real CBPIR v1 binary and return per-function arithmetic/index ops."""
    if len(blob) < 64 + 14 * 24:
        raise AssertionError(f"CBPIR blob too short: {len(blob)} bytes")
    magic, version = struct.unpack_from("<IH", blob, 0)
    if magic != CBPIR_MAGIC or version != 1:
        raise AssertionError(f"Invalid CBPIR header: magic={magic:#x} version={version}")

    sections: dict[int, tuple[int, int, int]] = {}
    for idx in range(14):
        kind, stride, offset, count = struct.unpack_from("<IIQQ", blob, 64 + idx * 24)
        sections[kind] = (stride, offset, count)

    _, str_off, str_cnt = sections[CBPIR_SEC_STRTAB]
    strtab = blob[str_off : str_off + str_cnt]

    sym_stride, sym_off, sym_cnt = sections[CBPIR_SEC_SYMTAB]
    syms: list[str] = []
    for i in range(sym_cnt):
        so, sl, _ = struct.unpack_from("<IIQ", blob, sym_off + i * sym_stride)
        syms.append(strtab[so : so + sl].decode("utf-8", errors="replace"))

    fn_stride, fn_off, fn_cnt = sections[CBPIR_SEC_FUNCDECLTAB]
    fn_names: list[str] = []
    for i in range(fn_cnt):
        name_sym, link_sym = struct.unpack_from("<II", blob, fn_off + i * fn_stride)
        name = syms[name_sym] if name_sym < len(syms) else f"fn_{i}"
        link = syms[link_sym] if link_sym < len(syms) else name
        fn_names.append(link or name)

    pod_stride, pod_off, pod_cnt = sections[CBPIR_SEC_PODTAB]
    inst_stride, inst_off, inst_cnt = sections[CBPIR_SEC_INSTTAB]
    out: dict[str, list[dict[str, int]]] = {}
    for i in range(pod_cnt):
        fn_id, _, _, insts_start, insts_len = struct.unpack_from("<IIIII", blob, pod_off + i * pod_stride)
        fname = fn_names[fn_id] if fn_id < len(fn_names) else f"fn_{fn_id}"
        ops: list[dict[str, int]] = []
        for j in range(insts_len):
            gi = insts_start + j
            if gi >= inst_cnt:
                raise AssertionError("CBPIR pod inst range out of bounds")
            opcode, flags, res_id, type_id, op0, op1, op2 = struct.unpack_from(
                "<HHIIIII", blob, inst_off + gi * inst_stride
            )
            if opcode in (
                CBPIR_OP_ADD,
                CBPIR_OP_SUB,
                CBPIR_OP_MUL,
                CBPIR_OP_NEG,
                CBPIR_OP_ARRAY_GET,
                CBPIR_OP_SLICE_INDEX,
            ):
                ops.append({"opcode": opcode, "flags": flags, "op2": op2})
        out[fname] = ops
    return out


def find_cbpir_fn(ops_by_fn: dict[str, list[dict[str, int]]], needle: str) -> list[dict[str, int]]:
    for name, ops in ops_by_fn.items():
        if needle in name:
            return ops
    raise AssertionError(f"Function matching {needle!r} not found in CBPIR: {sorted(ops_by_fn)}")


def extract_llvm_fn(ir: str, name_fragment: str) -> str:
    lines = ir.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.startswith("define ") and name_fragment in line:
            start = idx
            break
    if start is None:
        raise AssertionError(f"LLVM function matching {name_fragment!r} not found in IR")
    body: list[str] = []
    for line in lines[start:]:
        body.append(line)
        if line.strip() == "}":
            break
    return "\n".join(body)


def make_wake_capsule_v2(
    *,
    artifact_digest: str,
    initial_state: int = 2,
    expected_failure_code: str = "WAKE_LOST",
    expected_predicate: str = "wake_preserves_running_notification",
    expected_cause_ticket: int = 20,
    input_provenance: str = "captured",
    decisions: list[dict] | None = None,
    operation_id: int = 7,
    subject: int = 42,
) -> dict:
    if decisions is None:
        decisions = [
            {
                "seq": 1,
                "at_ns": 1000,
                "subject": subject,
                "operation_id": operation_id,
                "ticket": 10,
                "kind": 4096,
            },
            {
                "seq": 2,
                "at_ns": 2000,
                "subject": subject,
                "operation_id": operation_id,
                "ticket": 20,
                "kind": 4097,
            },
        ]
    doc = {
        "schema": "kov.replay-capsule.v2",
        "incident_id": "inc-wake-001",
        "build_id": BUILD_ID_A,
        "code_epoch": 1,
        "sut": {
            "adapter_id": "kova.runtime.wake.v1",
            "adapter_version": 1,
            "entrypoint": "wake_decision",
            "artifact_digest": artifact_digest,
        },
        "environment": {
            "seed": 1337,
            "clock_start_ns": 1000,
            "network_policy": "simulated_only",
            "external_writes_disabled": True,
        },
        "inputs": [
            {
                "provenance": input_provenance,
                "subject": subject,
                "operation_id": operation_id,
                "payload": initial_state,
            }
        ],
        "decisions": decisions,
        "expected": {
            "predicate_id": expected_predicate,
            "failure_code": expected_failure_code,
            "operation_id": operation_id,
            "causal_signature": [expected_cause_ticket],
        },
    }
    canon = json.dumps(doc, separators=(",", ":"))
    doc["content_digest"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return doc


def compute_verify_receipt(
    *,
    verdict: str = "PROVED",
    status: str = "proved",
    exit_code: int = 0,
    target_functions: list[str],
    salt: str,
) -> dict:
    scope_d = hashlib.sha256(f"scope:{salt}".encode()).hexdigest()
    config_d = hashlib.sha256(f"config:{salt}".encode()).hexdigest()
    source_d = hashlib.sha256(f"source:{salt}".encode()).hexdigest()
    dep_d = hashlib.sha256(f"dep:{salt}".encode()).hexdigest()
    cert_d = hashlib.sha256(f"cert:{salt}".encode()).hexdigest()
    inv_payload = (
        f"invalidation:v1\nscope={scope_d}\nconfig={config_d}\n"
        f"source={source_d}\ndependency={dep_d}\ncertificate={cert_d}"
    )
    inv_d = hashlib.sha256(inv_payload.encode()).hexdigest()
    rd_payload = (
        f"receipt_integrity:v1\nverdict={verdict}\nstatus={status}\n"
        f"exit_code={exit_code}\nfunctions={len(target_functions)}\ngoals_total=2\n"
        f"goals_proved=2\ngoals_failed=0\ngoals_timeout=0\ngoals_unknown=0\n"
        f"goals_unsupported=0\ngoals_emitted=0\ngoals_infra_error=0\nskipped_targets=0\n"
        f"trusted_premise_count=0\nbuiltin_assume_count=0\n"
        f"invalidation_digest={inv_d}"
    )
    rd = hashlib.sha256(rd_payload.encode()).hexdigest()
    return {
        "schema": "kova.verify.receipt.v1",
        "verifier_version": "kova-verify-v2",
        "verdict": verdict,
        "status": status,
        "exit_code": exit_code,
        "receipt_digest": rd,
        "invalidation": {
            "scope_digest": scope_d,
            "config_digest": config_d,
            "source_digest": source_d,
            "dependency_digest": dep_d,
            "certificate_digest": cert_d,
            "invalidation_digest": inv_d,
        },
        "summary": {
            "functions": len(target_functions),
            "goals_total": 2,
            "goals_proved": 2,
            "goals_failed": 0,
            "goals_timeout": 0,
            "goals_unknown": 0,
            "goals_unsupported": 0,
            "goals_emitted": 0,
            "goals_infra_error": 0,
            "skipped_targets": 0,
            "trusted_premise_count": 0,
            "builtin_assume_count": 0,
        },
        "scope": {"target_functions": target_functions},
    }


def make_recovery(
    *,
    receipt_id: str,
    build_id: str,
    target_fact_ids: list[str],
    target_functions: list[str],
    salt: str,
    receipt_fresh: bool = True,
    stale_reasons: list[str] | None = None,
    verdict: str = "PROVED",
    status: str = "proved",
) -> dict:
    return {
        "schema": "kova.verify.recovery.v1",
        "receipt_id": receipt_id,
        "build_id": build_id,
        "build_generation": "gen-2",
        "spec_version": "spec-v1",
        "rule_version": "rule-v1",
        "impl_version": "impl-v1",
        "model_id": "bv64-exact",
        "model_version": "model-v1",
        "platform": "arm64-apple-darwin",
        "receipt_fresh": receipt_fresh,
        "stale_reasons": stale_reasons or [],
        "target_fact_ids": target_fact_ids,
        "verify_receipt": compute_verify_receipt(
            verdict=verdict,
            status=status,
            target_functions=target_functions,
            salt=salt,
        ),
    }


PCO_DEMO_SOURCE = """\
package reconcile_demo

pub fn root_op(x: i64) -> i64 {
    return x - x
}

pub fn consumer_op(x: i64) -> i64 {
    return x - x
}

pub fn unrelated_op(x: i64) -> i64 {
    return x - x
}

fn main() -> i64 {
    let a = root_op(41)
    let b = consumer_op(99)
    let c = unrelated_op(1)
    return a + b + c
}
"""

FAULTY_WAKE_SOURCE = """\
package main
import std.os.{args}

fn main() -> i64 {
    let argv = args()
    let a = argv.as_slice()
    if a.len() < 10 || a.len() % 2 != 0 { return 2 }
    // Deterministic test-only faulty wake SUT: for state=2 (RUNNING), loses
    // notification and emits 2 instead of 3 (triggers WakeOracle WAKE_LOST).
    let mut i: i64 = 8
    while i < a.len() {
        println("2")
        i += 2
    }
    return 0
}
"""


def write_json(path: Path, obj: dict) -> Path:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    return path


def assert_eq(actual, expected, msg: str = "") -> None:
    if actual != expected:
        raise AssertionError(f"{msg}: expected {expected!r}, got {actual!r}")


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def run_reconciliation_suite(kova: Path, build_dir: Path) -> int:
    if not shutil.which("z3"):
        raise SystemExit("Mandatory solver `z3` not found in PATH")

    passed = 0
    with tempfile.TemporaryDirectory(prefix="obs_s7_", dir=build_dir) as tmp_str:
        td = Path(tmp_str)
        rt_env = {
            "KOVA_RT_LIB": str(build_dir / "libkova_rt.a"),
            "KEEL_RT_LIB": str(build_dir / "libkova_rt.a"),
            "KOVA_BUILD_DIR": str(build_dir),
        }

        # Build the real concrete wake SUT (`tests/obs053/s7/wake.kova`) and a
        # test-only faulty wake SUT for R4 reproduction (`--release` links
        # libkova_rt.a statically so the macOS sandbox-exec profile needs no
        # external dylib reads).
        correct_wake_exe = td / "wake_correct"
        r = run_cmd([str(kova), "build", "--release", str(HERE / "wake.kova"), "-o", str(correct_wake_exe)], env=rt_env)
        assert_eq(r.returncode, 0, f"build wake.kova failed:\n{r.stdout}\n{r.stderr}")
        correct_digest = sha256_file(correct_wake_exe)

        faulty_src = td / "wake_faulty.kova"
        faulty_src.write_text(FAULTY_WAKE_SOURCE, encoding="utf-8")
        faulty_wake_exe = td / "wake_faulty"
        r = run_cmd([str(kova), "build", "--release", str(faulty_src), "-o", str(faulty_wake_exe)], env=rt_env)
        assert_eq(r.returncode, 0, f"build wake_faulty.kova failed:\n{r.stdout}\n{r.stderr}")
        faulty_digest = sha256_file(faulty_wake_exe)

        # ── Case 1: Valid transcript without adapter -> R2 ───────────────────
        cap_r2 = write_json(td / "cap_r2.json", make_wake_capsule_v2(artifact_digest=correct_digest))
        r = run_cmd([str(kova), "obs", "replay", str(cap_r2), "--fidelity=R2", "--json"])
        assert_eq(r.returncode, 0, f"Case 1 failed: {r.stdout}\n{r.stderr}")
        d1 = json.loads(r.stdout)
        assert_eq(d1["schema"], "kova.evidence.v3", "Case 1 schema")
        assert_eq(d1["replay"]["achieved"], "R2", "Case 1 achieved")
        assert_eq(d1["replay"]["sut_executed"], False, "Case 1 sut_executed")
        passed += 1
        print("[PASS] 01/21 Valid transcript without adapter -> R2")

        # ── Case 2: Concrete correct SUT -> R3 (+ --emit-regression) ─────────
        reg_kova = td / "wake_regression.kova"
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r2),
                "--fidelity=R3",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={correct_wake_exe}",
                f"--emit-regression={reg_kova}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": correct_digest},
        )
        assert_eq(r.returncode, 0, f"Case 2 failed: {r.stdout}\n{r.stderr}")
        d2 = json.loads(r.stdout)
        assert_eq(d2["replay"]["achieved"], "R3", "Case 2 achieved")
        assert_eq(d2["replay"]["sut_executed"], True, "Case 2 sut_executed")
        assert_eq(d2["replay"]["failure_reproduced"], False, "Case 2 failure_reproduced")
        assert_eq(d2["replay"]["deterministic"], True, "Case 2 deterministic")
        assert_eq(d2["replay"]["state_after"], 3, "Case 2 real wake_decision(2) == 3")
        assert_true(reg_kova.is_file(), "Case 2 --emit-regression file created")
        r_reg = run_cmd([str(kova), "run", str(reg_kova)], env=rt_env)
        assert_eq(r_reg.returncode, 0, f"Case 2 emitted regression failed: {r_reg.stdout}\n{r_reg.stderr}")
        r3_report_path = write_json(td / "replay_r3_ok.json", d2)
        passed += 1
        print("[PASS] 02/21 Concrete correct SUT -> R3 (real wake_decision(2)==3 + regression passes)")

        # ── Case 3: Faulty SUT reproducing target violation -> R4 ────────────
        cap_r4 = write_json(td / "cap_r4.json", make_wake_capsule_v2(artifact_digest=faulty_digest))
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r4),
                "--fidelity=R4",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={faulty_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": faulty_digest},
        )
        assert_eq(r.returncode, 0, f"Case 3 failed: {r.stdout}\n{r.stderr}")
        d3 = json.loads(r.stdout)
        assert_eq(d3["replay"]["achieved"], "R4", "Case 3 achieved")
        assert_eq(d3["replay"]["sut_executed"], True, "Case 3 sut_executed")
        assert_eq(d3["replay"]["failure_reproduced"], True, "Case 3 failure_reproduced")
        assert_eq(d3["replay"]["deterministic"], True, "Case 3 deterministic")
        assert_eq(d3["replay"]["failure_code"], "WAKE_LOST", "Case 3 failure_code")
        assert_eq(d3["replay"]["state_after"], 2, "Case 3 state_after")
        r4_report_path = write_json(td / "replay_r4_repro.json", d3)
        passed += 1
        print("[PASS] 03/21 Faulty SUT reproducing target violation -> R4")

        # ── Case 4: Different failure at same site -> R3, signature mismatch ─
        cap_diff = write_json(
            td / "cap_diff_sig.json",
            make_wake_capsule_v2(
                artifact_digest=faulty_digest,
                expected_failure_code="DUPLICATE_ENQUEUE",
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_diff),
                "--fidelity=R4",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={faulty_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": faulty_digest},
        )
        assert_eq(r.returncode, 5, f"Case 4 expected exit 5: {r.stdout}\n{r.stderr}")
        d4 = json.loads(r.stdout)
        assert_eq(d4["replay"]["achieved"], "R3", "Case 4 achieved R3")
        assert_eq(d4["replay"]["sut_executed"], True, "Case 4 sut_executed")
        assert_eq(d4["replay"]["failure_reproduced"], False, "Case 4 signature mismatch")
        assert_eq(d4["replay"]["failure_code"], "WAKE_LOST", "Case 4 actual failure unchanged")
        passed += 1
        print("[PASS] 04/21 Different failure at same site -> R3, signature mismatch (exit 5)")

        # ── Case 5: Captured expectation changed -> actual SUT output unchanged
        cap_alt_exp = write_json(
            td / "cap_alt_exp.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                expected_failure_code="TOTALLY_DIFFERENT_EXPECTATION",
                expected_predicate="unrelated_predicate",
                expected_cause_ticket=9999,
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_alt_exp),
                "--fidelity=R3",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": correct_digest},
        )
        assert_eq(r.returncode, 0, f"Case 5 failed: {r.stdout}\n{r.stderr}")
        d5 = json.loads(r.stdout)
        assert_eq(d5["replay"]["state_after"], d2["replay"]["state_after"], "Case 5 state_after unchanged")
        assert_eq(d5["replay"]["failure_code"], d2["replay"]["failure_code"], "Case 5 failure_code unchanged")
        passed += 1
        print("[PASS] 05/21 Captured expectation changed -> actual SUT output unchanged")

        # ── Case 6: Missing payload -> R3 unavailable (exit 4) ───────────────
        cap_missing = write_json(
            td / "cap_missing.json",
            make_wake_capsule_v2(artifact_digest=correct_digest, input_provenance="synthesized"),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_missing),
                "--fidelity=R3",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": correct_digest},
        )
        assert_eq(r.returncode, 4, f"Case 6 expected exit 4: {r.stdout}\n{r.stderr}")
        passed += 1
        print("[PASS] 06/21 Missing/non-captured payload -> R3 unavailable (exit 4)")

        # ── Case 7: Unknown TLC action -> explicitly incomplete replay (exit 4)
        cap_unknown = write_json(
            td / "cap_unknown_tlc.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                decisions=[
                    {"seq": 1, "at_ns": 1000, "subject": 42, "operation_id": 7, "ticket": 10, "kind": 4096},
                    {"seq": 2, "at_ns": 2000, "subject": 42, "operation_id": 7, "ticket": 20, "kind": 4098},
                ],
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_unknown),
                "--fidelity=R3",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": correct_digest},
        )
        assert_eq(r.returncode, 4, f"Case 7 expected exit 4: {r.stdout}\n{r.stderr}")
        passed += 1
        print("[PASS] 07/21 Unknown TLC action (0x1002) -> rejected / incomplete replay (exit 4)")

        # ── Case 8: Decision count > 256 -> reject unavailable fidelity (exit 4)
        many_decisions = [
            {
                "seq": i,
                "at_ns": 1000 + i * 10,
                "subject": 42,
                "operation_id": 7,
                "ticket": i * 10,
                "kind": 4096 if i == 1 else 4097,
            }
            for i in range(1, 258)
        ]
        cap_257 = write_json(
            td / "cap_257.json",
            make_wake_capsule_v2(artifact_digest=correct_digest, decisions=many_decisions),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_257),
                "--fidelity=R3",
                "--adapter=kova.runtime.wake.v1",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_SHA256": correct_digest},
        )
        assert_eq(r.returncode, 4, f"Case 8 expected exit 4: {r.stdout}\n{r.stderr}")
        passed += 1
        print("[PASS] 08/21 Decision count > 256 -> reject unavailable fidelity (exit 4)")

        # ── Build real PCO demo + operation dictionary for Cases 9–21 ────────
        pco_src = td / "reconcile_demo.kova"
        pco_src.write_text(PCO_DEMO_SOURCE, encoding="utf-8")
        cas_dir = td / "warm_cas"
        cas_dir.mkdir()

        base_cbpir = td / "base.cbpir"
        base_ll = td / "base.ll"
        op_dict_path = td / "op_dict.json"
        r = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--emit-cbpir={base_cbpir}",
                f"--emit-op-dict={op_dict_path}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(base_ll),
            ],
            env=rt_env,
        )
        assert_eq(r.returncode, 0, f"Baseline live PCO build failed:\n{r.stdout}\n{r.stderr}")
        assert_true("pco-stats: elided=3" in r.stderr, f"Expected 3 elided ops in baseline:\n{r.stderr}")

        base_ops = parse_cbpir_ops(base_cbpir.read_bytes())
        base_ir = base_ll.read_text(encoding="utf-8")
        for fn_name in ("root_op", "consumer_op", "unrelated_op"):
            fops = find_cbpir_fn(base_ops, fn_name)
            assert_true(
                any((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) != 0 for op in fops),
                f"Baseline CBPIR for {fn_name} must have CBPIR_FLAG_NO_OVERFLOW set: {fops}",
            )
            fll = extract_llvm_fn(base_ir, fn_name)
            assert_true(".with.overflow." not in fll, f"Baseline LLVM IR for {fn_name} should be elided:\n{fll}")
            assert_true("keel_trap_with_kind(i32 3," not in fll, f"Baseline LLVM IR for {fn_name} had trap:\n{fll}")

        op_dict = json.loads(op_dict_path.read_text(encoding="utf-8"))
        rows_by_fn = {row["function_name"]: row for row in op_dict["rows"]}
        assert_eq(set(rows_by_fn.keys()), {"root_op", "consumer_op", "unrelated_op"}, "op_dict functions")

        # Seed a ledger with root_op -> consumer_op dependency and independent unrelated_op.
        root_row = rows_by_fn["root_op"]
        cons_row = rows_by_fn["consumer_op"]
        unrel_row = rows_by_fn["unrelated_op"]

        base_ledger = {
            "schema": "kova.verify.conflict.ledger.v1",
            "facts": [
                {
                    "fact_id": root_row["fact_id"],
                    "function": "root_op",
                    "verify_verdict": "PROVED",
                    "build_id": BUILD_ID_A,
                    "build_generation": "gen-1",
                    "spec_version": "spec-v1",
                    "rule_version": "rule-v1",
                    "impl_version": "impl-v1",
                    "model_id": "bv64-exact",
                    "model_version": "model-v1",
                    "platform": "arm64-apple-darwin",
                    "depends_on": [],
                    "consumers": [cons_row["fact_id"]],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_add",
                            "site_key": root_row["site_key"],
                            "vc_key": root_row["vc_key"],
                            "bit_width": 64,
                            "signed": True,
                        }
                    ],
                    "status": "active",
                },
                {
                    "fact_id": cons_row["fact_id"],
                    "function": "consumer_op",
                    "verify_verdict": "PROVED",
                    "build_id": BUILD_ID_A,
                    "build_generation": "gen-1",
                    "spec_version": "spec-v1",
                    "rule_version": "rule-v1",
                    "impl_version": "impl-v1",
                    "model_id": "bv64-exact",
                    "model_version": "model-v1",
                    "platform": "arm64-apple-darwin",
                    "depends_on": [root_row["fact_id"]],
                    "consumers": [],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_sub",
                            "site_key": cons_row["site_key"],
                            "vc_key": cons_row["vc_key"],
                            "bit_width": 64,
                            "signed": True,
                        }
                    ],
                    "status": "active",
                },
                {
                    "fact_id": unrel_row["fact_id"],
                    "function": "unrelated_op",
                    "verify_verdict": "PROVED",
                    "build_id": BUILD_ID_A,
                    "build_generation": "gen-1",
                    "spec_version": "spec-v1",
                    "rule_version": "rule-v1",
                    "impl_version": "impl-v1",
                    "model_id": "bv64-exact",
                    "model_version": "model-v1",
                    "platform": "arm64-apple-darwin",
                    "depends_on": [],
                    "consumers": [],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_mul",
                            "site_key": unrel_row["site_key"],
                            "vc_key": unrel_row["vc_key"],
                            "bit_width": 64,
                            "signed": True,
                        }
                    ],
                    "status": "active",
                },
            ],
            "preserved_witnesses": [],
            "generation_entries": [],
            "spec_inheritance_blocks": [],
        }
        ledger_path = write_json(td / "ledger.json", base_ledger)

        # Normalize op_dict build_id to BUILD_ID_A so binding matches ledger build_id.
        op_dict_bound = copy.deepcopy(op_dict)
        op_dict_bound["build_id"] = BUILD_ID_A
        for row in op_dict_bound["rows"]:
            row["build_id"] = BUILD_ID_A
        op_dict_bound_path = write_json(td / "op_dict_bound.json", op_dict_bound)

        # ── Case 9: Duplicate observation key (top-level & nested witness) ───
        dup_top = td / "dup_top.json"
        dup_top.write_text(
            '{"schema":"kova.obs.verify.observation.v1","fact_id":"a","violation_observed":true,"violation_observed":false}\n',
            encoding="utf-8",
        )
        r = run_cmd([str(kova), "verify", "reconcile", "--ledger", str(ledger_path), "--obs", str(dup_top), "--json"])
        assert_eq(r.returncode, 2, f"Case 9a expected exit 2: {r.stderr}")
        assert_true("duplicate JSON key" in r.stderr, f"Case 9a stderr: {r.stderr}")

        dup_nested = td / "dup_nested.json"
        dup_nested.write_text(
            '{"schema":"kova.obs.verify.observation.v1","fact_id":"' + root_row["fact_id"] + '",'
            '"build_id":"' + BUILD_ID_A + '","violation_observed":true,'
            '"witness":{"witness_id":"w1","seq":1,"seq":2}}\n',
            encoding="utf-8",
        )
        r = run_cmd([str(kova), "verify", "reconcile", "--ledger", str(ledger_path), "--obs", str(dup_nested), "--json"])
        assert_eq(r.returncode, 2, f"Case 9b expected exit 2: {r.stderr}")
        assert_true("duplicate JSON key" in r.stderr, f"Case 9b stderr: {r.stderr}")
        passed += 1
        print("[PASS] 09/21 Duplicate observation key (top-level & nested) -> rejected (exit 2)")

        # ── Case 11: Missing premise -> Inconclusive (bound via op-dict!) ────
        cap_digest = hashlib.sha256(b"obs-s7-capture-001").hexdigest()
        obs_missing_premise = write_json(
            td / "obs_missing_premise.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-missing-prem",
                "operation_id": root_row["operation_id"],
                "capture_digest": cap_digest,
                "witness_event": "ev-missing-prem",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 0,  # Unknown premise!
                "premise_pass_mask": 1,
                "ticket": 77,
                "attempt": 77,
                "code_epoch": 1,
                "identity_valid": True,
                # Deliberately forge user-authored claims to verify reconciler ignores them!
                "probe_complete": True,
                "coverage": "complete",
                "confidence": "high",
                "in_proof_domain": True,
                "violation_observed": True,
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
                "spec_version": "spec-v1",
                "rule_version": "rule-v1",
                "impl_version": "impl-v1",
                "model_id": "bv64-exact",
                "model_version": "model-v1",
                "platform": "arm64-apple-darwin",
            },
        )
        r = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(op_dict_bound_path),
            "--obs", str(obs_missing_premise),
            "--json",
        ])
        assert_eq(r.returncode, 0, f"Case 11 expected exit 0: {r.stdout}\n{r.stderr}")
        d11 = json.loads(r.stdout)
        assert_eq(d11["decisions"][0]["classification"], "probe_gap", "Case 11 classification")
        assert_eq(d11["summary"]["quarantined_total"], 0, "Case 11 zero quarantines")
        passed += 1
        print("[PASS] 11/21 Missing premise (forged probe_complete=true rejected) -> probe_gap / inconclusive")

        # ── Case 12: Different build -> Coexistence ──────────────────────────
        obs_diff_build = write_json(
            td / "obs_diff_build.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-diff-build",
                "fact_id": root_row["fact_id"],
                "build_id": BUILD_ID_B,
                "build_generation": "gen-2",
                "spec_version": "spec-v1",
                "rule_version": "rule-v1",
                "impl_version": "impl-v1",
                "model_id": "bv64-exact",
                "model_version": "model-v1",
                "platform": "arm64-apple-darwin",
                "violation_observed": True,
                "probe_complete": True,
                "coverage": "complete",
                "confidence": "high",
            },
        )
        r = run_cmd([str(kova), "verify", "reconcile", "--ledger", str(ledger_path), "--obs", str(obs_diff_build), "--json"])
        assert_eq(r.returncode, 0, f"Case 12 expected exit 0: {r.stdout}\n{r.stderr}")
        d12 = json.loads(r.stdout)
        assert_eq(d12["verdict"], "COEXIST", "Case 12 verdict")
        assert_eq(d12["decisions"][0]["classification"], "cross_build_coexist", "Case 12 classification")
        assert_eq(d12["summary"]["quarantined_total"], 0, "Case 12 zero quarantines")
        passed += 1
        print("[PASS] 12/21 Different build -> cross_build_coexist")

        # ── Case 13: Spec drift -> Block inheritance ─────────────────────────
        obs_spec_drift = write_json(
            td / "obs_spec_drift.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-spec-drift",
                "fact_id": root_row["fact_id"],
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
                "spec_version": "spec-v2",
                "business_goal_changed": True,
                "violation_observed": True,
                "probe_complete": True,
                "coverage": "complete",
                "confidence": "high",
            },
        )
        r = run_cmd([str(kova), "verify", "reconcile", "--ledger", str(ledger_path), "--obs", str(obs_spec_drift), "--json"])
        assert_eq(r.returncode, 0, f"Case 13 expected exit 0: {r.stdout}\n{r.stderr}")
        d13 = json.loads(r.stdout)
        assert_eq(d13["decisions"][0]["classification"], "spec_version_drift", "Case 13 classification")
        assert_eq(d13["decisions"][0]["auto_inherit_blocked"], True, "Case 13 auto_inherit_blocked")
        assert_eq(d13["proved"], False, "Case 13 proved=false")
        assert_eq(d13["summary"]["quarantined_total"], 0, "Case 13 zero quarantines")
        passed += 1
        print("[PASS] 13/21 Spec drift -> spec_version_drift & block inheritance")

        # ── Prepare warm cache build with clean store gen 1 for Case 19 ──────
        qstore = td / ".kova" / "verify" / "obs"
        r_init = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_bound_path),
            "--format=evidence-v3",
        ])
        assert_eq(r_init.returncode, 0, f"Init quarantine store failed: {r_init.stdout}\n{r_init.stderr}")
        d_init = json.loads(r_init.stdout)
        assert_eq(d_init["schema"], "kova.evidence.v3", "Init evidence-v3 schema")
        assert_eq(d_init["verification"]["quarantine_generation"], 1, "Init gen 1")

        # Warm build against gen 1 (clean store, 0 quarantines)
        warm_exe_1 = td / "demo_warm"
        r_w1 = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--quarantine-store={qstore}",
                "--prove-stats",
                "-o", str(warm_exe_1),
            ],
            env=rt_env,
        )
        assert_eq(r_w1.returncode, 0, f"Warm build gen 1 failed: {r_w1.stdout}\n{r_w1.stderr}")
        assert_true("pco-stats: elided=3" in r_w1.stderr, f"Warm build gen 1 expected elided=3: {r_w1.stderr}")
        assert_eq(run_cmd([str(warm_exe_1)]).returncode, 0, "Warm build gen 1 binary run")

        # ── Case 10: Same-build complete contradiction -> Direct quarantine ──
        obs_contradiction = write_json(
            td / "obs_contradiction.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-true-conflict-root",
                "operation_id": root_row["operation_id"],
                "capture_digest": cap_digest,
                "witness_event": "ev-root-overflow-1",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 501,
                "attempt": 501,
                "code_epoch": 1,
                "identity_valid": True,
                "missing_wakeup": True,  # Local arithmetic witness MUST NOT be suppressed by irrelevant wake gap!
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
                "spec_version": "spec-v1",
                "rule_version": "rule-v1",
                "impl_version": "impl-v1",
                "model_id": "bv64-exact",
                "model_version": "model-v1",
                "platform": "arm64-apple-darwin",
                "witness": {
                    "witness_id": "wit-root-001",
                    "build_id": BUILD_ID_A,
                    "build_generation": "gen-1",
                    "seq": 19,
                    "event_id": 19,
                    "event": "check_fail",
                    "fn": "root_op",
                },
            },
        )
        ev3_conflict_path = td / "evidence_v3_conflict.json"
        r_c = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_bound_path),
            "--replay-report", str(r4_report_path),
            "--obs", str(obs_contradiction),
            "--incident-id", "inc-reconcile-001",
            "--emit-evidence-v3", str(ev3_conflict_path),
            "--format=evidence-v3",
        ])
        assert_eq(r_c.returncode, 12, f"Case 10 expected exit 12: {r_c.stdout}\n{r_c.stderr}")
        d10 = json.loads(r_c.stdout)
        assert_eq(d10["schema"], "kova.evidence.v3", "Case 10 evidence.v3 schema")
        assert_eq(d10["incident_id"], "inc-reconcile-001", "Case 10 incident_id")
        assert_eq(d10["replay"]["achieved"], "R4", "Case 10 replay R4 embedded")
        assert_eq(d10["verification"]["classification"], "same_build_contradiction", "Case 10 classification")
        assert_eq(d10["verification"]["quarantine_generation"], 2, "Case 10 generation advanced to 2")
        assert_eq(d10["verification"]["direct"], [root_row["fact_id"]], "Case 10 direct")
        assert_eq(d10["verification"]["transitive"], [cons_row["fact_id"]], "Case 10 transitive")
        assert_eq(d10["verification"]["next_build_action"], "retain_checks", "Case 10 next_build_action")
        assert_true((qstore / "generations" / "2" / "quarantine.json").is_file(), "Case 10 quarantine.json persisted")
        assert_true((qstore / "generations" / "2" / "manifest.json").is_file(), "Case 10 manifest.json persisted")
        assert_true(ev3_conflict_path.is_file(), "Case 10 --emit-evidence-v3 written")
        witness_files = list((qstore / "witnesses").glob("*/observation.json"))
        assert_true(len(witness_files) >= 1, "Case 10 immutable witness persisted")
        passed += 1
        print("[PASS] 10/21 Same-build complete contradiction -> direct quarantine (gen 2 + kova.evidence.v3)")

        # ── Case 21: Replayed incident -> Idempotent ledger generation ───────
        r_dup_inc = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_bound_path),
            "--obs", str(obs_contradiction),
            "--format=evidence-v3",
        ])
        assert_eq(r_dup_inc.returncode, 12, f"Case 21 expected exit 12: {r_dup_inc.stdout}\n{r_dup_inc.stderr}")
        d21 = json.loads(r_dup_inc.stdout)
        assert_eq(d21["verification"]["quarantine_generation"], 2, "Case 21 generation stays 2")
        assert_eq(d21["verification"]["idempotent_noop"], True, "Case 21 idempotent_noop=true")
        assert_eq((qstore / "current").read_text(encoding="utf-8").strip(), "2", "Case 21 current pointer unchanged")
        passed += 1
        print("[PASS] 21/21 Replayed incident -> idempotent ledger generation (stays gen 2)")

        # ── Cases 14, 15, 19: Warm-cache rebuild + REAL CBPIR & LLVM IR check restoration
        q_cbpir = td / "quarantined.cbpir"
        q_ll = td / "quarantined.ll"
        r_q = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--quarantine-store={qstore}",
                f"--emit-cbpir={q_cbpir}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(q_ll),
            ],
            env=rt_env,
        )
        assert_eq(r_q.returncode, 0, f"Quarantined rebuild failed:\n{r_q.stdout}\n{r_q.stderr}")
        assert_true("pco-stats: elided=1" in r_q.stderr, f"Expected ONLY 1 elided op after quarantine:\n{r_q.stderr}")

        q_ops = parse_cbpir_ops(q_cbpir.read_bytes())
        q_ir = q_ll.read_text(encoding="utf-8")

        # Direct quarantined root_op: check RESTORED in BOTH CBPIR and LLVM IR!
        root_q_ops = find_cbpir_fn(q_ops, "root_op")
        assert_true(
            all((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) == 0 for op in root_q_ops),
            f"root_op CBPIR must clear CBPIR_FLAG_NO_OVERFLOW: {root_q_ops}",
        )
        root_q_ll = extract_llvm_fn(q_ir, "root_op")
        assert_true("@llvm.ssub.with.overflow.i64" in root_q_ll, f"root_op LLVM IR missing checked sub:\n{root_q_ll}")
        assert_true("keel_trap_with_kind(i32 3," in root_q_ll, f"root_op LLVM IR missing overflow trap:\n{root_q_ll}")

        # Case 14: Transitive consumer_op: check RESTORED in BOTH CBPIR and LLVM IR!
        cons_q_ops = find_cbpir_fn(q_ops, "consumer_op")
        assert_true(
            all((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) == 0 for op in cons_q_ops),
            f"consumer_op CBPIR must clear CBPIR_FLAG_NO_OVERFLOW: {cons_q_ops}",
        )
        cons_q_ll = extract_llvm_fn(q_ir, "consumer_op")
        assert_true("@llvm.ssub.with.overflow.i64" in cons_q_ll, f"consumer_op LLVM IR missing checked sub:\n{cons_q_ll}")
        assert_true("keel_trap_with_kind(i32 3," in cons_q_ll, f"consumer_op LLVM IR missing overflow trap:\n{cons_q_ll}")
        passed += 1
        print("[PASS] 14/21 Transitive consumer -> check restored in REAL CBPIR & LLVM IR")

        # Case 15: Unrelated unrelated_op: REMAINS ELIGIBLE in BOTH CBPIR and LLVM IR!
        unrel_q_ops = find_cbpir_fn(q_ops, "unrelated_op")
        assert_true(
            any((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) != 0 for op in unrel_q_ops),
            f"unrelated_op CBPIR must retain CBPIR_FLAG_NO_OVERFLOW: {unrel_q_ops}",
        )
        unrel_q_ll = extract_llvm_fn(q_ir, "unrelated_op")
        assert_true("sub nsw i64" in unrel_q_ll, f"unrelated_op LLVM IR lost elided sub nsw:\n{unrel_q_ll}")
        assert_true(".with.overflow." not in unrel_q_ll, f"unrelated_op LLVM IR unexpectedly checked:\n{unrel_q_ll}")
        assert_true("keel_trap_with_kind(i32 3," not in unrel_q_ll, f"unrelated_op LLVM IR unexpectedly trapped:\n{unrel_q_ll}")
        passed += 1
        print("[PASS] 15/21 Unrelated proof fact -> remains eligible in REAL CBPIR & LLVM IR")

        # Case 19: Warm-cache native executable rebuild against changed policy gen 2!
        warm_exe_2 = td / "demo_warm"
        r_w2 = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--quarantine-store={qstore}",
                "--prove-stats",
                "-o", str(warm_exe_2),
            ],
            env=rt_env,
        )
        assert_eq(r_w2.returncode, 0, f"Case 19 warm rebuild failed: {r_w2.stdout}\n{r_w2.stderr}")
        assert_true("pco-stats: elided=1" in r_w2.stderr, f"Case 19 warm cache must recompile to elided=1: {r_w2.stderr}")
        assert_eq(run_cmd([str(warm_exe_2)]).returncode, 0, "Case 19 warm rebuilt binary runs")
        passed += 1
        print("[PASS] 19/21 Policy generation changes with warm cache -> recompiles affected package")

        # ── Case 20: Invalid quarantine store -> Checked lowering (fail-closed)
        bad_store = td / "corrupt_store"
        shutil.copytree(qstore, bad_store)
        (bad_store / "generations" / "2" / "quarantine.json").write_text("{corrupt json", encoding="utf-8")
        bad_cbpir = td / "bad_store.cbpir"
        bad_ll = td / "bad_store.ll"
        r_bad = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--quarantine-store={bad_store}",
                f"--emit-cbpir={bad_cbpir}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(bad_ll),
            ],
            env=rt_env,
        )
        assert_eq(r_bad.returncode, 0, f"Case 20 build failed: {r_bad.stdout}\n{r_bad.stderr}")
        assert_true("retaining checks" in r_bad.stderr, f"Case 20 missing fail-closed message:\n{r_bad.stderr}")
        assert_true("pco-stats: elided=0" in r_bad.stderr, f"Case 20 must elide 0 ops:\n{r_bad.stderr}")
        bad_ops = parse_cbpir_ops(bad_cbpir.read_bytes())
        bad_ir = bad_ll.read_text(encoding="utf-8")
        for fn_name in ("root_op", "consumer_op", "unrelated_op"):
            fops = find_cbpir_fn(bad_ops, fn_name)
            assert_true(
                all((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) == 0 for op in fops),
                f"Case 20 CBPIR for {fn_name} must retain checks: {fops}",
            )
            fll = extract_llvm_fn(bad_ir, fn_name)
            assert_true(".with.overflow." in fll, f"Case 20 LLVM IR for {fn_name} must retain overflow check:\n{fll}")
            assert_true("keel_trap_with_kind(i32 3," in fll, f"Case 20 LLVM IR for {fn_name} must retain trap:\n{fll}")
        passed += 1
        print("[PASS] 20/21 Invalid quarantine store -> fail-closed checked lowering in REAL CBPIR & LLVM IR")

        # ── Case 16: Same-build recovery receipt -> Reject (exit 12) ─────────
        rec_same = write_json(
            td / "rec_same_build.json",
            make_recovery(
                receipt_id="rec-same-1",
                build_id=BUILD_ID_A,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="same-build-1",
            ),
        )
        r_s16 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--recover", str(rec_same),
            "--json",
        ])
        assert_eq(r_s16.returncode, 12, f"Case 16 expected exit 12: {r_s16.stdout}\n{r_s16.stderr}")
        d16 = json.loads(r_s16.stdout)
        assert_eq(d16["recoveries"][0]["outcome"], "rejected_same_build", "Case 16 outcome")
        passed += 1
        print("[PASS] 16/21 Same-build recovery receipt -> rejected_same_build (exit 12)")

        # ── Case 17: Stale recovery receipt -> Reject (exit 12) ──────────────
        rec_stale = write_json(
            td / "rec_stale.json",
            make_recovery(
                receipt_id="rec-stale-1",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="stale-1",
                receipt_fresh=False,
                stale_reasons=["source_modified"],
            ),
        )
        r_s17 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--recover", str(rec_stale),
            "--json",
        ])
        assert_eq(r_s17.returncode, 12, f"Case 17 expected exit 12: {r_s17.stdout}\n{r_s17.stderr}")
        d17 = json.loads(r_s17.stdout)
        assert_eq(d17["recoveries"][0]["outcome"], "rejected_stale_receipt", "Case 17 outcome")
        passed += 1
        print("[PASS] 17/21 Stale recovery receipt -> rejected_stale_receipt (exit 12)")

        # ── Case 18: Valid post-fix receipt -> Scoped recovery (+ rebuild check)
        rec_valid = write_json(
            td / "rec_valid.json",
            make_recovery(
                receipt_id="rec-postfix-ok",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="postfix-ok-2",
            ),
        )
        # First verify recovery is blocked if paired with R4 replay where bug STILL reproduces!
        r_blk = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--replay-report", str(r4_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_blk.returncode, 12, f"Case 18a replay-reproduced must block recovery: {r_blk.stdout}")
        assert_eq(json.loads(r_blk.stdout)["recoveries"][0]["outcome"], "rejected_replay_reproduced", "Case 18a outcome")

        # Now recover with valid post-fix receipt + R3 non-reproducing concrete replay report!
        r_rec = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--replay-report", str(r3_report_path),
            "--recover", str(rec_valid),
            "--format=evidence-v3",
        ])
        assert_eq(r_rec.returncode, 0, f"Case 18 expected exit 0: {r_rec.stdout}\n{r_rec.stderr}")
        d18 = json.loads(r_rec.stdout)
        assert_eq(d18["schema"], "kova.evidence.v3", "Case 18 schema")
        assert_eq(d18["verification"]["recovery"], "recovered", "Case 18 recovery state")
        assert_eq(d18["verification"]["direct"], [], "Case 18 direct cleared")
        assert_eq(d18["verification"]["transitive"], [], "Case 18 transitive cleared")
        assert_eq(d18["verification"]["next_build_action"], "allow_eligible", "Case 18 next_build_action")
        assert_true(
            any(ref["kind"] == "witness" for ref in d18["evidence_refs"]),
            "Case 18 original witness preserved in evidence_refs",
        )

        # Verify post-recovery rebuild restores proof elisions in REAL CBPIR & LLVM IR!
        rec_cbpir = td / "recovered.cbpir"
        rec_ll = td / "recovered.ll"
        r_post = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--quarantine-store={qstore}",
                f"--emit-cbpir={rec_cbpir}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(rec_ll),
            ],
            env=rt_env,
        )
        assert_eq(r_post.returncode, 0, f"Case 18 post-recovery build failed: {r_post.stdout}\n{r_post.stderr}")
        assert_true("pco-stats: elided=3" in r_post.stderr, f"Case 18 post-recovery expected elided=3: {r_post.stderr}")
        rec_ops = parse_cbpir_ops(rec_cbpir.read_bytes())
        rec_ir = rec_ll.read_text(encoding="utf-8")
        for fn_name in ("root_op", "consumer_op", "unrelated_op"):
            fops = find_cbpir_fn(rec_ops, fn_name)
            assert_true(
                any((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) != 0 for op in fops),
                f"Case 18 post-recovery CBPIR for {fn_name} should restore elision: {fops}",
            )
            fll = extract_llvm_fn(rec_ir, fn_name)
            assert_true(".with.overflow." not in fll, f"Case 18 post-recovery LLVM IR for {fn_name} should be elided:\n{fll}")
        passed += 1
        print("[PASS] 18/21 Valid post-fix receipt -> scoped recovery + post-recovery CBPIR/LLVM restoration")

        # Bonus verification: --obs-check-mode=canary retains checks while tagging operation_id in CBPIR!
        canary_cbpir = td / "canary.cbpir"
        canary_ll = td / "canary.ll"
        r_can = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                "--obs-check-mode=canary",
                f"--emit-cbpir={canary_cbpir}",
                "--emit-llvm",
                "-o", str(canary_ll),
            ],
            env=rt_env,
        )
        assert_eq(r_can.returncode, 0, f"Canary build failed: {r_can.stdout}\n{r_can.stderr}")
        can_ops = parse_cbpir_ops(canary_cbpir.read_bytes())
        can_ir = canary_ll.read_text(encoding="utf-8")
        for fn_name in ("root_op", "consumer_op", "unrelated_op"):
            fops = find_cbpir_fn(can_ops, fn_name)
            assert_true(all((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) == 0 for op in fops), f"Canary CBPIR {fn_name} keeps check")
            assert_true(any(op["op2"] > 0 for op in fops), f"Canary CBPIR {fn_name} carries compact operation_id: {fops}")
            fll = extract_llvm_fn(can_ir, fn_name)
            assert_true(".with.overflow." in fll, f"Canary LLVM IR {fn_name} keeps checked op")
        print("[PASS] Canary check mode retains checks and tags compact operation_id in CBPIR")

    assert_eq(passed, 21, "Total §30 cases executed")
    print(f"OBS-S7 reconciliation suite: ALL {passed}/21 §30 cases PASSED!")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--suite", choices=("reconciliation", "all"), default="reconciliation")
    args = parser.parse_args()
    build_dir = args.build_dir.resolve()
    kova = build_dir / "stage1-bin" / "kova"
    if not kova.is_file():
        kova = build_dir / "kova"
    if not kova.is_file():
        raise SystemExit(f"Compiled `kova` binary not found in {build_dir}")
    return run_reconciliation_suite(kova, build_dir)


if __name__ == "__main__":
    raise SystemExit(main())
