#!/usr/bin/env python3
"""End-to-end verification suite for Kova 0.5.3 OBS-S7 (RFC §19–§22 & §30).

Exercises ALL 21 required §30 cases plus targeted R1 hardening regression and
negative tests against a real Stage-1 compiler build:
- Real concrete SUT execution (`tests/obs053/s7/wake.kova` -> `WakeReplayAdapter`
  -> exported `kova_replay_wake_decision_v1` in `runtime/coro/stackless.kova`),
- Positive R4 using a real faulty revision of production `runtime/coro/stackless.kova::wake_decision`
  linked into `tests/obs053/s7/wake.kova`,
- Negative R4 rejecting synthetic constant-output workers and unauthenticated capture provenance,
- Authenticated compact telemetry (KOP3 dictionary digest verification, duplicate ID rejection,
  explicit fact/build conflict rejection, missing code_epoch rejection, ledger VC/receipt check),
- Real Z3 live PCO lowering with stable build-wide operation IDs (never renumbered after quarantine),
- Fail-closed resolution when an active quarantine entry cannot map to a renamed function,
- Transactional locked quarantine store: explicit `--ledger` re-seeding rejection, stale generation
  rejection, concurrent reconciliation serialization, rollback/empty-pointer/incomplete-history rejection,
- Terminal-only deduplication allowing `probe_gap` -> completed contradiction upgrades,
- Real runtime shadow & canary telemetry (`kova_obs_shadow_observe_i64`), `ShadowWindow` budget
  exhaustion (`0x1205`), and runtime-emitted `SHADOW_DIVERGENCE` (`0x1204`) contradiction delivery,
- Recovery evidence binding (candidate build, artifact digest, epoch, operation, preserved witness),
- Direct binary CBPIR (`CBPIR_FLAG_NO_OVERFLOW` & `op2`) and LLVM IR inspection proving real check
  restoration and unrelated elision preservation.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import json
import os
from pathlib import Path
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

WAKE_ADAPTER_ID = "kova.runtime.wake.v1"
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


def make_sealed_capture_bundle(path: Path, *, build_id: str, code_epoch: int) -> tuple[Path, str]:
    """Write a real sealed capture bundle manifest on disk and return (path, sha256)."""
    bundle = {
        "schema": "kova.capture.bundle.v1",
        "build_id": build_id,
        "code_epoch": code_epoch,
        "adapter_id": WAKE_ADAPTER_ID,
    }
    path.write_text(json.dumps(bundle, separators=(",", ":")) + "\n", encoding="utf-8")
    return path, sha256_file(path)


def make_wake_capsule_v2(
    *,
    artifact_digest: str,
    build_id: str,
    code_epoch: int = 1,
    initial_state: int = 2,
    expected_failure_code: str = "WAKE_LOST",
    expected_predicate: str = "wake_preserves_running_notification",
    expected_cause_ticket: int = 20,
    input_provenance: str = "captured",
    decisions: list[dict] | None = None,
    operation_id: int = 7,
    subject: int = 42,
    witness_digest: str = "",
    capture_bundle_path: Path | None = None,
    capture_bundle_sha: str = "",
    include_capture_provenance: bool = True,
    tamper_seal: bool = False,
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
    bundle_sha = capture_bundle_sha or (
        sha256_file(capture_bundle_path)
        if capture_bundle_path is not None and capture_bundle_path.is_file()
        else hashlib.sha256(f"bundle:{build_id}:{code_epoch}:{operation_id}".encode()).hexdigest()
    )
    seal_preimage = (
        f"kova.capture.seal.v1|{bundle_sha}|{build_id}|{code_epoch}|{WAKE_ADAPTER_ID}|{artifact_digest}"
    )
    seal = hashlib.sha256(seal_preimage.encode()).hexdigest()
    if tamper_seal:
        seal = ("0" if seal[0] != "0" else "1") + seal[1:]
    doc: dict = {
        "schema": "kov.replay-capsule.v2",
        "incident_id": "inc-wake-001",
        "build_id": build_id,
        "code_epoch": code_epoch,
        "sut": {
            "adapter_id": WAKE_ADAPTER_ID,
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
    if witness_digest:
        doc["witness_digest"] = witness_digest
    if include_capture_provenance:
        prov: dict = {
            "bundle_sha256": bundle_sha,
            "build_id": build_id,
            "code_epoch": code_epoch,
            "sealed_capture_digest": seal,
        }
        if capture_bundle_path is not None:
            prov["bundle_path"] = str(capture_bundle_path)
        doc["capture_provenance"] = prov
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
    artifact_digest: str = "",
    code_epoch: int | None = None,
    operation_id: int = 0,
    witness_digest: str = "",
) -> dict:
    doc: dict = {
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
    if artifact_digest:
        doc["artifact_digest"] = artifact_digest
    if code_epoch is not None:
        doc["code_epoch"] = code_epoch
    if operation_id > 0:
        doc["operation_id"] = operation_id
    if witness_digest:
        doc["witness_digest"] = witness_digest
    return doc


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
    let mut i: i64 = 0
    let mut acc: i64 = 0
    while i < 300 {
        acc = acc + root_op(41 + i) + consumer_op(99 + i) + unrelated_op(1 + i)
        i += 1
    }
    return acc
}
"""

PCO_DEMO_RENAMED_SOURCE = """\
package reconcile_demo

pub fn renamed_root_op(x: i64) -> i64 {
    return x - x
}

pub fn consumer_op(x: i64) -> i64 {
    return x - x
}

pub fn unrelated_op(x: i64) -> i64 {
    return x - x
}

fn main() -> i64 {
    return renamed_root_op(41) + consumer_op(99) + unrelated_op(1)
}
"""

SYNTHETIC_CONSTANT_WORKER_SOURCE = """\
package main
import std.os.{args}

fn main() -> i64 {
    let argv = args()
    let a = argv.as_slice()
    if a.len() < 10 || a.len() % 2 != 0 { return 2 }
    // Synthetic constant-output worker that deliberately embeds the literal
    // string "kova_replay_wake_decision_v1" in rodata, yet NEVER exports the
    // real symbol in its symbol table. Must STILL be rejected by nm check!
    let decoy = "kova_replay_wake_decision_v1"
    if decoy.len() == 0 { return 9 }
    let mut i: i64 = 8
    while i < a.len() {
        println("2")
        i += 2
    }
    return 0
}
"""

REAL_DIVERGENCE_PROBE_SOURCE = """\
package main

extern "C" fn kova_obs_shadow_observe_bounds(op_id: i64, check_mode: i64, idx: i64, len: i64) -> i64
extern "C" fn kova_obs_shadow_observe_i64(op_id: i64, check_mode: i64, op_kind: i64, lhs: i64, rhs: i64, res: i64) -> i64

fn main() -> i64 {
    // 1. Genuine out-of-bounds divergence (idx=5 >= len=4) with ZERO env fault injection!
    let _ = unsafe { kova_obs_shadow_observe_bounds(1, 3, 5, 4) }
    // 2. Genuine signed i64 addition overflow divergence (INT64_MAX + 1) with ZERO env fault injection!
    let _ = unsafe { kova_obs_shadow_observe_i64(2, 3, 7, 9223372036854775807, 1, 0) }
    return 0
}
"""


def write_json(path: Path, obj: dict) -> Path:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    return path


def assert_eq(actual, expected, msg: str = "") -> None:
    if actual != expected:
        raise AssertionError(f"{msg}: expected {expected!r}, got {actual!r}")


def assert_true(cond: bool, msg: str = "") -> None:
    if not cond:
        raise AssertionError(msg)


def build_real_faulty_production_wake_sut(
    kova: Path, build_dir: Path, td: Path
) -> tuple[Path, str]:
    """Compile the REAL `tests/obs053/s7/wake.kova` (`WakeReplayAdapter`) linked
    against a deliberately faulty revision of the production
    `runtime/coro/stackless.kova::wake_decision` transition."""
    faulty_src_root = td / "faulty_src_root"
    (faulty_src_root / "runtime" / "coro").mkdir(parents=True)
    os.symlink(ROOT / "std", faulty_src_root / "std")
    for entry in (ROOT / "runtime").iterdir():
        if entry.name == "coro":
            continue
        os.symlink(entry, faulty_src_root / "runtime" / entry.name)
    for entry in (ROOT / "runtime" / "coro").iterdir():
        if entry.name == "stackless.kova":
            continue
        os.symlink(entry, faulty_src_root / "runtime" / "coro" / entry.name)

    orig_stackless = (ROOT / "runtime" / "coro" / "stackless.kova").read_text(encoding="utf-8")
    target_line = "    if state == RUNNING { return NOTIFIED }"
    assert_true(
        target_line in orig_stackless,
        "Expected production wake_decision RUNNING -> NOTIFIED line in runtime/coro/stackless.kova",
    )
    faulty_stackless = orig_stackless.replace(
        target_line,
        "    if state == RUNNING { return RUNNING } // test-only faulty revision: wake loss",
        1,
    )
    faulty_stackless_path = faulty_src_root / "runtime" / "coro" / "stackless.kova"
    faulty_stackless_path.write_text(faulty_stackless, encoding="utf-8")

    faulty_obj = td / "coro_stackless.o"
    r_obj = run_cmd(
        [
            str(kova),
            "build",
            str(faulty_stackless_path),
            "--emit-obj",
            "--export-only",
            "--release",
            "-o",
            str(faulty_obj),
        ],
        env={
            "KOVA_SOURCE_ROOT": str(faulty_src_root),
            "KEEL_SOURCE_ROOT": str(faulty_src_root),
            "KOVA_STD_DIR": str(faulty_src_root / "std"),
            "KOVA_NO_CACHE": "1",
        },
    )
    assert_eq(r_obj.returncode, 0, f"compile faulty stackless.kova failed:\n{r_obj.stdout}\n{r_obj.stderr}")

    faulty_rt_dir = td / "faulty_rt"
    faulty_rt_dir.mkdir()
    # Copy libkova_rt.a (not symlink!) so canonical realpath(KOVA_RT_LIB) stays
    # inside faulty_rt_dir where our mutated libkova_rt_core.a resides.
    shutil.copy2(build_dir / "libkova_rt.a", faulty_rt_dir / "libkova_rt.a")
    for lib in ("libkova_rt_obs_stub.a", "libkova_crypto_rt.a", "libkova_rt_compact.a"):
        src_lib = build_dir / lib
        if src_lib.exists():
            os.symlink(src_lib, faulty_rt_dir / lib)
    faulty_core = faulty_rt_dir / "libkova_rt_core.a"
    shutil.copy2(build_dir / "libkova_rt_core.a", faulty_core)
    r_ar = subprocess.run(["ar", "r", str(faulty_core), str(faulty_obj)], capture_output=True, text=True)
    assert_eq(r_ar.returncode, 0, f"ar update libkova_rt_core.a failed: {r_ar.stderr}")
    r_rl = subprocess.run(["ranlib", str(faulty_core)], capture_output=True, text=True)
    assert_eq(r_rl.returncode, 0, f"ranlib failed: {r_rl.stderr}")

    faulty_wake_exe = td / "wake_faulty_prod"
    r_link = run_cmd(
        [str(kova), "build", "--release", str(HERE / "wake.kova"), "-o", str(faulty_wake_exe)],
        env={
            "KOVA_RT_LIB": str(faulty_rt_dir / "libkova_rt.a"),
            "KEEL_RT_LIB": str(faulty_rt_dir / "libkova_rt.a"),
            "KOVA_BUILD_DIR": str(faulty_rt_dir),
            "KOVA_NO_CACHE": "1",
        },
    )
    assert_eq(
        r_link.returncode,
        0,
        f"link wake.kova with faulty production stackless.kova failed:\n{r_link.stdout}\n{r_link.stderr}",
    )
    return faulty_wake_exe, sha256_file(faulty_wake_exe)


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

        # ── Build real PCO demo + authenticated operation dictionary first ───
        # Using the REAL compiler-emitted `build_id` and `proof_receipt` (no
        # unauthenticated mutation of `op_dict.json`).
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
        BUILD_ID_A = op_dict["build_id"]
        rows_by_fn = {row["function_name"]: row for row in op_dict["rows"]}
        assert_eq(set(rows_by_fn.keys()), {"root_op", "consumer_op", "unrelated_op"}, "op_dict functions")
        root_row = rows_by_fn["root_op"]
        cons_row = rows_by_fn["consumer_op"]
        unrel_row = rows_by_fn["unrelated_op"]

        # Verify exact CBPIR op2 == op_dict operation_id in baseline!
        for fn_name, row in rows_by_fn.items():
            fops = find_cbpir_fn(base_ops, fn_name)
            assert_true(
                any(op["op2"] == row["operation_id"] for op in fops),
                f"Baseline CBPIR {fn_name} op2 must equal op_dict operation_id={row['operation_id']}: {fops}",
            )

        # Build the REAL concrete production wake SUT (`tests/obs053/s7/wake.kova`),
        # a REAL faulty revision of production `runtime/coro/stackless.kova::wake_decision`
        # linked through `tests/obs053/s7/wake.kova`, and a synthetic constant-output
        # worker for negative R4 rejection testing!
        correct_wake_exe = td / "wake_correct"
        r = run_cmd([str(kova), "build", "--release", str(HERE / "wake.kova"), "-o", str(correct_wake_exe)], env=rt_env)
        assert_eq(r.returncode, 0, f"build wake.kova failed:\n{r.stdout}\n{r.stderr}")
        correct_digest = sha256_file(correct_wake_exe)

        faulty_wake_exe, faulty_digest = build_real_faulty_production_wake_sut(kova, build_dir, td)

        synth_src = td / "wake_synthetic.kova"
        synth_src.write_text(SYNTHETIC_CONSTANT_WORKER_SOURCE, encoding="utf-8")
        synth_exe = td / "wake_synthetic"
        r = run_cmd([str(kova), "build", "--release", str(synth_src), "-o", str(synth_exe)], env=rt_env)
        assert_eq(r.returncode, 0, f"build wake_synthetic.kova failed:\n{r.stdout}\n{r.stderr}")
        synth_digest = sha256_file(synth_exe)

        # Sealed capture bundle files on disk for Build A (epoch 1) and Build B (epoch 2).
        cap_bundle_a, cap_bundle_a_sha = make_sealed_capture_bundle(
            td / "sealed_capture_build_a.json", build_id=BUILD_ID_A, code_epoch=1
        )
        cap_bundle_b, cap_bundle_b_sha = make_sealed_capture_bundle(
            td / "sealed_capture_build_b.json", build_id=BUILD_ID_B, code_epoch=2
        )

        # ── Case 1: Valid transcript without adapter -> R2 ───────────────────
        cap_r2 = write_json(
            td / "cap_r2.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                operation_id=root_row["operation_id"],
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r = run_cmd([str(kova), "obs", "replay", str(cap_r2), "--fidelity=R2", "--json"])
        assert_eq(r.returncode, 0, f"Case 1 failed: {r.stdout}\n{r.stderr}")
        d1 = json.loads(r.stdout)
        assert_eq(d1["schema"], "kova.evidence.v3", "Case 1 schema")
        assert_eq(d1["replay"]["achieved"], "R2", "Case 1 achieved")
        assert_eq(d1["replay"]["sut_executed"], False, "Case 1 sut_executed")
        r2_report_path = write_json(td / "replay_r2_only.json", d1)
        passed += 1
        print("[PASS] 01/21 Valid transcript without adapter -> R2")

        # ── Case 2: Concrete correct SUT -> R3 (+ --emit-regression) ─────────
        reg_kova = td / "wake_regression.kova"
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r2),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                f"--capture-bundle={cap_bundle_a}",
                f"--emit-regression={reg_kova}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r.returncode, 0, f"Case 2 failed: {r.stdout}\n{r.stderr}")
        d2 = json.loads(r.stdout)
        assert_eq(d2["replay"]["achieved"], "R3", "Case 2 achieved")
        assert_eq(d2["replay"]["sut_executed"], True, "Case 2 sut_executed")
        assert_eq(d2["replay"]["failure_reproduced"], False, "Case 2 failure_reproduced")
        assert_eq(d2["replay"]["deterministic"], True, "Case 2 deterministic")
        assert_eq(d2["replay"]["state_after"], 3, "Case 2 real wake_decision(2) == 3")
        assert_eq(d2["replay"]["artifact_digest"], correct_digest, "Case 2 artifact_digest bound")
        assert_eq(d2["replay"]["operation_id"], root_row["operation_id"], "Case 2 operation_id bound")
        assert_true(reg_kova.is_file(), "Case 2 --emit-regression file created")
        r_reg = run_cmd([str(kova), "run", str(reg_kova)], env=rt_env)
        assert_eq(r_reg.returncode, 0, f"Case 2 emitted regression failed: {r_reg.stdout}\n{r_reg.stderr}")
        r3_build_a_report_path = write_json(td / "replay_r3_build_a.json", d2)
        passed += 1
        print("[PASS] 02/21 Concrete correct SUT -> R3 (real wake_decision(2)==3 + regression passes)")

        # ── Case 3: Real faulty production wake_decision revision -> R4 ──────
        cap_r4 = write_json(
            td / "cap_r4.json",
            make_wake_capsule_v2(
                artifact_digest=faulty_digest,
                build_id=BUILD_ID_A,
                operation_id=root_row["operation_id"],
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r4),
                "--fidelity=R4",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={faulty_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{faulty_digest}"},
        )
        assert_eq(r.returncode, 0, f"Case 3 failed: {r.stdout}\n{r.stderr}")
        d3 = json.loads(r.stdout)
        assert_eq(d3["replay"]["achieved"], "R4", "Case 3 achieved")
        assert_eq(d3["replay"]["sut_executed"], True, "Case 3 sut_executed")
        assert_eq(d3["replay"]["failure_reproduced"], True, "Case 3 failure_reproduced")
        assert_eq(d3["replay"]["deterministic"], True, "Case 3 deterministic")
        assert_eq(d3["replay"]["failure_code"], "WAKE_LOST", "Case 3 failure_code")
        assert_eq(d3["replay"]["state_after"], 2, "Case 3 state_after")
        passed += 1
        print("[PASS] 03/21 Faulty production wake_decision revision -> R4 via WakeReplayAdapter")

        # R1/R2-Finding #10 Negative Tests: synthetic constant-output worker (even with
        # decoy rodata string!), tampered on-disk capture file, & bad capture provenance!
        cap_synth = write_json(
            td / "cap_synth.json",
            make_wake_capsule_v2(
                artifact_digest=synth_digest,
                build_id=BUILD_ID_A,
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r_synth = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_synth),
                "--fidelity=R4",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={synth_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{synth_digest}"},
        )
        assert_eq(r_synth.returncode, 4, f"Synthetic worker with decoy string must be rejected by nm (exit 4): {r_synth.stdout}\n{r_synth.stderr}")

        tampered_bundle = td / "tampered_bundle_disk.json"
        tampered_bundle.write_text('{"schema":"kova.capture.bundle.v1","build_id":"tampered","code_epoch":1}\n', encoding="utf-8")
        r_tamp_disk = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r2),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                f"--capture-bundle={tampered_bundle}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r_tamp_disk.returncode, 3, f"Tampered on-disk capture bundle must be rejected (exit 3): {r_tamp_disk.stdout}")

        cap_no_prov = write_json(
            td / "cap_no_prov.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                include_capture_provenance=False,
            ),
        )
        r_np = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_no_prov),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r_np.returncode, 4, f"Missing capture_provenance must be rejected (exit 4): {r_np.stdout}")

        cap_bad_seal = write_json(
            td / "cap_bad_seal.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
                tamper_seal=True,
            ),
        )
        r_bs = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_bad_seal),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r_bs.returncode, 3, f"Tampered capture seal must be rejected (exit 3): {r_bs.stdout}")
        print("[PASS] R2-10 Synthetic worker (with decoy rodata) rejected by nm; on-disk capture bundle verified")

        # ── Case 4: Different failure at same site -> R3, signature mismatch ─
        cap_diff = write_json(
            td / "cap_diff_sig.json",
            make_wake_capsule_v2(
                artifact_digest=faulty_digest,
                build_id=BUILD_ID_A,
                expected_failure_code="DUPLICATE_ENQUEUE",
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_diff),
                "--fidelity=R4",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={faulty_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{faulty_digest}"},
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
                build_id=BUILD_ID_A,
                expected_failure_code="TOTALLY_DIFFERENT_EXPECTATION",
                expected_predicate="unrelated_predicate",
                expected_cause_ticket=9999,
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_alt_exp),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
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
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                input_provenance="synthesized",
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_missing),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r.returncode, 4, f"Case 6 expected exit 4: {r.stdout}\n{r.stderr}")
        passed += 1
        print("[PASS] 06/21 Missing/non-captured payload -> R3 unavailable (exit 4)")

        # ── Case 7: Unknown TLC action -> explicitly incomplete replay (exit 4)
        cap_unknown = write_json(
            td / "cap_unknown_tlc.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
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
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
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
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                decisions=many_decisions,
            ),
        )
        r = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_257),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r.returncode, 4, f"Case 8 expected exit 4: {r.stdout}\n{r.stderr}")
        passed += 1
        print("[PASS] 08/21 Decision count > 256 -> reject unavailable fidelity (exit 4)")

        # Seed a ledger with authentic compiler-emitted build_id, proof_receipt,
        # site_key, vc_key, and root_op -> consumer_op dependency!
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
                    "receipt_digest": root_row["proof_receipt"],
                    "depends_on": [],
                    "consumers": [cons_row["fact_id"]],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_sub",
                            "site_key": root_row["site_key"],
                            "vc_key": root_row["vc_key"],
                        }
                    ],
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
                    "receipt_digest": cons_row["proof_receipt"],
                    "depends_on": [root_row["fact_id"]],
                    "consumers": [],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_sub",
                            "site_key": cons_row["site_key"],
                            "vc_key": cons_row["vc_key"],
                        }
                    ],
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
                    "receipt_digest": unrel_row["proof_receipt"],
                    "depends_on": [],
                    "consumers": [],
                    "runtime_protections": ["overflow_check"],
                    "pco_facts": [
                        {
                            "fact": "no_overflow",
                            "vc_goal": "overflow_sub",
                            "site_key": unrel_row["site_key"],
                            "vc_key": unrel_row["vc_key"],
                        }
                    ],
                },
            ],
        }
        ledger_path = write_json(td / "base_ledger.json", base_ledger)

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

        # R1-Finding #6 Negative Tests: tampered dictionary digest, duplicate op_id,
        # missing code_epoch, conflicting fact_id, and ledger VC/receipt mismatch!
        tampered_dict = copy.deepcopy(op_dict)
        tampered_dict["build_id"] = BUILD_ID_B
        for row in tampered_dict["rows"]:
            row["build_id"] = BUILD_ID_B
        tampered_dict_path = write_json(td / "op_dict_tampered.json", tampered_dict)
        r_td = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(tampered_dict_path),
            "--json",
        ])
        assert_eq(r_td.returncode, 2, f"Tampered op-dict must be rejected (exit 2): {r_td.stdout}\n{r_td.stderr}")
        assert_true("dictionary_digest mismatch" in r_td.stderr, f"Expected digest mismatch error: {r_td.stderr}")

        dup_id_dict = copy.deepcopy(op_dict)
        dup_id_dict["rows"][1]["operation_id"] = dup_id_dict["rows"][0]["operation_id"]
        dup_id_dict_path = write_json(td / "op_dict_dupid.json", dup_id_dict)
        r_di = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(dup_id_dict_path),
            "--json",
        ])
        assert_eq(r_di.returncode, 2, f"Duplicate op_id in op-dict must be rejected (exit 2): {r_di.stderr}")
        assert_true("duplicate operation_id" in r_di.stderr, f"Expected duplicate op_id error: {r_di.stderr}")

        cap_digest = hashlib.sha256(b"obs-s7-capture-001").hexdigest()
        obs_no_epoch = write_json(
            td / "obs_no_epoch.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-no-epoch",
                "operation_id": root_row["operation_id"],
                "capture_digest": cap_digest,
                "witness_event": "ev-no-epoch",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 11,
                "attempt": 11,
                "identity_valid": True,
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
            },
        )
        r_ne = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_no_epoch),
            "--json",
        ])
        assert_eq(r_ne.returncode, 0, f"Missing code_epoch should be probe_gap: {r_ne.stdout}\n{r_ne.stderr}")
        assert_eq(json.loads(r_ne.stdout)["decisions"][0]["classification"], "probe_gap", "Missing code_epoch -> probe_gap")

        obs_fact_conflict = write_json(
            td / "obs_fact_conflict.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-fact-conflict",
                "fact_id": unrel_row["fact_id"],  # Conflicts with root_row["operation_id"]!
                "operation_id": root_row["operation_id"],
                "capture_digest": cap_digest,
                "witness_event": "ev-conflict",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 12,
                "attempt": 12,
                "code_epoch": 1,
                "identity_valid": True,
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
            },
        )
        r_fc = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_fact_conflict),
            "--json",
        ])
        assert_eq(r_fc.returncode, 0, f"Conflicting fact_id should be probe_gap: {r_fc.stdout}\n{r_fc.stderr}")
        assert_eq(json.loads(r_fc.stdout)["summary"]["quarantined_total"], 0, "Conflicting fact_id -> 0 quarantines")

        bad_vc_ledger = copy.deepcopy(base_ledger)
        bad_vc_ledger["facts"][0]["pco_facts"][0]["vc_key"] = "0" * 64
        bad_vc_ledger_path = write_json(td / "bad_vc_ledger.json", bad_vc_ledger)
        obs_valid_for_vc_check = write_json(
            td / "obs_vc_check.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-vc-check",
                "operation_id": root_row["operation_id"],
                "capture_digest": cap_digest,
                "witness_event": "ev-vc-check",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 13,
                "attempt": 13,
                "code_epoch": 1,
                "identity_valid": True,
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
        r_vc = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(bad_vc_ledger_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_valid_for_vc_check),
            "--json",
        ])
        assert_eq(r_vc.returncode, 0, f"Mismatched ledger VC key must not quarantine: {r_vc.stdout}\n{r_vc.stderr}")
        assert_eq(json.loads(r_vc.stdout)["summary"]["quarantined_total"], 0, "Mismatched VC key -> 0 quarantines")

        # R2-06: Empty receipt_digest or empty pco_facts in ledger MUST fail closed!
        empty_rcpt_ledger = copy.deepcopy(base_ledger)
        empty_rcpt_ledger["facts"][0]["receipt_digest"] = ""
        empty_rcpt_path = write_json(td / "empty_rcpt_ledger.json", empty_rcpt_ledger)
        r_er = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(empty_rcpt_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_valid_for_vc_check),
            "--json",
        ])
        assert_eq(r_er.returncode, 0, f"R2-06 empty ledger receipt_digest must not quarantine: {r_er.stderr}")
        assert_eq(json.loads(r_er.stdout)["summary"]["quarantined_total"], 0, "R2-06 empty receipt_digest -> 0 quarantines")

        empty_pco_ledger = copy.deepcopy(base_ledger)
        empty_pco_ledger["facts"][0]["pco_facts"] = []
        empty_pco_path = write_json(td / "empty_pco_ledger.json", empty_pco_ledger)
        r_epco = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(empty_pco_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_valid_for_vc_check),
            "--json",
        ])
        assert_eq(r_epco.returncode, 0, f"R2-06 empty ledger pco_facts must not quarantine: {r_epco.stderr}")
        assert_eq(json.loads(r_epco.stdout)["summary"]["quarantined_total"], 0, "R2-06 empty pco_facts -> 0 quarantines")
        print("[PASS] R2-06 Tampered op-dict, duplicate op_id, missing epoch, fact conflict, VC mismatch & empty ledger auth rejected")

        # ── Case 11: Missing premise -> Inconclusive (bound via op-dict!) ────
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
            "--op-dict", str(op_dict_path),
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
            "--op-dict", str(op_dict_path),
            "--format=evidence-v3",
        ])
        assert_eq(r_init.returncode, 0, f"Init quarantine store failed: {r_init.stdout}\n{r_init.stderr}")
        d_init = json.loads(r_init.stdout)
        assert_eq(d_init["schema"], "kova.evidence.v3", "Init evidence-v3 schema")
        assert_eq(d_init["verification"]["quarantine_generation"], 1, "Init gen 1")

        # R1-Finding #9 Regression Test: probe_gap submitted first MUST NOT block
        # subsequent upgrade to complete evidence for the EXACT SAME incident!
        upgrade_cap = hashlib.sha256(b"obs-s7-upgrade-cap").hexdigest()
        obs_upgrade_gap = write_json(
            td / "obs_upgrade_gap.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-upg-1",
                "operation_id": root_row["operation_id"],
                "capture_digest": upgrade_cap,
                "witness_event": "ev-upgrade-1",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 0,  # Incomplete first!
                "premise_pass_mask": 1,
                "ticket": 91,
                "attempt": 91,
                "code_epoch": 1,
                "identity_valid": True,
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
        r_ug = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_upgrade_gap),
            "--json",
        ])
        assert_eq(r_ug.returncode, 0, f"R1-09 probe_gap submit failed: {r_ug.stdout}\n{r_ug.stderr}")
        assert_eq(json.loads(r_ug.stdout)["summary"]["quarantined_total"], 0, "R1-09 probe_gap leaves 0 quarantines")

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

        # ── Case 10 (+ R1-09 upgrade): Same-build complete contradiction -> Direct quarantine
        obs_contradiction = write_json(
            td / "obs_contradiction.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-upg-1",
                "operation_id": root_row["operation_id"],
                "capture_digest": upgrade_cap,
                "witness_event": "ev-upgrade-1",  # Exact same incident upgraded to complete!
                "check_kind": 1,
                "check_outcome": 0x1202,  # CHECK_FAIL
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 91,
                "attempt": 91,
                "code_epoch": 1,
                "identity_valid": True,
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
                    "bundle": "obs-s7.kbnd",
                    "fn": "root_op",
                },
            },
        )
        ev3_q_path = td / "evidence_quarantine.json"
        r_c10 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_contradiction),
            "--incident-id", "inc-root-001",
            f"--emit-evidence-v3={ev3_q_path}",
            "--json",
        ])
        assert_eq(r_c10.returncode, 12, f"Case 10 expected exit 12: {r_c10.stdout}\n{r_c10.stderr}")
        d10 = json.loads(r_c10.stdout)
        assert_eq(d10["verdict"], "QUARANTINED", "Case 10 verdict")
        assert_eq(d10["summary"]["quarantined_direct"], 1, "Case 10 direct count")
        assert_eq(d10["summary"]["quarantined_transitive"], 1, "Case 10 transitive count")
        assert_eq(len(d10["preserved_witnesses"]), 1, "Case 10 preserved witness")
        preserved_wit_sha = d10["preserved_witnesses"][0]["raw_witness_sha256"]
        assert_eq(len(preserved_wit_sha), 64, "Case 10 preserved witness SHA-256")
        ev3_q = json.loads(ev3_q_path.read_text(encoding="utf-8"))
        assert_eq(ev3_q["schema"], "kova.evidence.v3", "Case 10 evidence-v3 schema")
        assert_eq(ev3_q["verification"]["quarantine_generation"], 2, "Case 10 generation 2")
        assert_eq(ev3_q["verification"]["direct"], [root_row["fact_id"]], "Case 10 direct list")
        assert_eq(ev3_q["verification"]["transitive"], [cons_row["fact_id"]], "Case 10 transitive list")
        assert_eq(ev3_q["verification"]["next_build_action"], "retain_checks", "Case 10 next_build_action")
        assert_true((qstore / "generations" / "2" / "manifest.json").is_file(), "gen 2 manifest exists")
        assert_true((qstore / "generations" / "2" / "quarantine.json").is_file(), "gen 2 quarantine exists")
        assert_true((qstore / "head").read_text(encoding="utf-8").strip() == "2", "monotonic head == 2")
        passed += 1
        print("[PASS] 10/21 Same-build complete contradiction (+ R1-09 probe_gap upgrade) -> direct quarantine (gen 2)")

        # ── Case 21: Replayed incident -> Idempotent ledger generation ───────
        r_c21 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--obs", str(obs_contradiction),
            "--format=evidence-v3",
        ])
        assert_eq(r_c21.returncode, 12, f"Case 21 expected exit 12: {r_c21.stdout}\n{r_c21.stderr}")
        d21 = json.loads(r_c21.stdout)
        assert_eq(d21["verification"]["quarantine_generation"], 2, "Case 21 idempotent gen stays 2")
        assert_eq((qstore / "current").read_text(encoding="utf-8").strip(), "2", "Case 21 current stays 2")
        passed += 1
        print("[PASS] 21/21 Replayed terminal incident -> idempotent ledger generation (stays gen 2)")

        # R1-Finding #2 Negative Test: Re-seeding initialized store with original clean --ledger MUST FAIL!
        r_reseed = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--ledger", str(ledger_path),
            "--json",
        ])
        assert_eq(r_reseed.returncode, 2, f"R1-02 clean --ledger re-seeding must fail: {r_reseed.stdout}\n{r_reseed.stderr}")
        assert_true("cannot re-seed" in r_reseed.stderr, f"R1-02 stderr: {r_reseed.stderr}")
        assert_eq((qstore / "current").read_text(encoding="utf-8").strip(), "2", "R1-02 gen still 2 after rejected re-seed")
        print("[PASS] R1-02 Explicit --ledger re-seeding against initialized store rejected; quarantine preserved")

        # R1-Finding #3 Negative Test: Stale --expected-generation rejected + Concurrent writers serialized!
        r_stale_gen = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--expected-generation", "1",
            "--json",
        ])
        assert_eq(r_stale_gen.returncode, 2, f"R1-03 stale expected-generation must fail: {r_stale_gen.stderr}")
        assert_true("stale --expected-generation" in r_stale_gen.stderr, f"R1-03 stderr: {r_stale_gen.stderr}")

        conc_store = td / "conc_store"
        r_ci = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--quarantine-store", str(conc_store),
            "--op-dict", str(op_dict_path),
            "--json",
        ])
        assert_eq(r_ci.returncode, 0, f"R1-03 conc_store init failed: {r_ci.stderr}")
        obs_unrel_c = write_json(
            td / "obs_unrel_conc.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-unrel-conc",
                "operation_id": unrel_row["operation_id"],
                "capture_digest": hashlib.sha256(b"conc-unrel-cap").hexdigest(),
                "witness_event": "ev-conc-unrel",
                "check_kind": 1,
                "check_outcome": 0x1202,
                "premise_known_mask": 1,
                "premise_pass_mask": 1,
                "ticket": 55,
                "attempt": 55,
                "code_epoch": 1,
                "identity_valid": True,
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
                "spec_version": "spec-v1",
                "rule_version": "rule-v1",
                "impl_version": "impl-v1",
                "model_id": "bv64-exact",
                "model_version": "model-v1",
                "platform": "arm64-apple-darwin",
                "witness": {"witness_id": "wit-unrel-conc", "build_id": BUILD_ID_A, "fn": "unrelated_op"},
            },
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                run_cmd,
                [
                    str(kova), "verify", "reconcile",
                    "--quarantine-store", str(conc_store),
                    "--op-dict", str(op_dict_path),
                    "--obs", str(obs_contradiction),
                    "--json",
                ],
            )
            f2 = pool.submit(
                run_cmd,
                [
                    str(kova), "verify", "reconcile",
                    "--quarantine-store", str(conc_store),
                    "--op-dict", str(op_dict_path),
                    "--obs", str(obs_unrel_c),
                    "--json",
                ],
            )
            rc1, rc2 = f1.result(), f2.result()
        assert_eq(rc1.returncode, 12, f"R1-03 concurrent writer 1 failed: {rc1.stdout}\n{rc1.stderr}")
        assert_eq(rc2.returncode, 12, f"R1-03 concurrent writer 2 failed: {rc2.stdout}\n{rc2.stderr}")
        assert_eq((conc_store / "current").read_text(encoding="utf-8").strip(), "3", "R1-03 both concurrent writers committed sequentially -> gen 3")
        pol3 = json.loads((conc_store / "generations" / "3" / "quarantine.json").read_text(encoding="utf-8"))
        direct_ids_3 = {e["fact_id"] for e in pol3["direct"]}
        assert_eq(direct_ids_3, {root_row["fact_id"], unrel_row["fact_id"]}, "R1-03 neither concurrent contradiction lost")
        print("[PASS] R1-03 Stale generation rejected & concurrent reconcilers serialized with zero lost updates")

        # ── Cases 14, 15, 19 & R1-07: Rebuild with gen 2 quarantine & inspect REAL CBPIR + LLVM IR + op_dict!
        q_cbpir = td / "quarantined.cbpir"
        q_ll = td / "quarantined.ll"
        q_op_dict_path = td / "quarantined_op_dict.json"
        r_q = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--global-cache-dir={cas_dir}",
                f"--quarantine-store={qstore}",
                f"--emit-cbpir={q_cbpir}",
                f"--emit-op-dict={q_op_dict_path}",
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

        # Case 15 + R1-07: Unrelated unrelated_op REMAINS ELIGIBLE and keeps EXACT stable operation_id!
        unrel_q_ops = find_cbpir_fn(q_ops, "unrelated_op")
        assert_true(
            any((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) != 0 for op in unrel_q_ops),
            f"unrelated_op CBPIR must retain CBPIR_FLAG_NO_OVERFLOW: {unrel_q_ops}",
        )
        assert_true(
            any(op["op2"] == unrel_row["operation_id"] for op in unrel_q_ops),
            f"R1-07 unrelated_op CBPIR op2 must preserve pre-quarantine ID {unrel_row['operation_id']}: {unrel_q_ops}",
        )
        q_op_dict = json.loads(q_op_dict_path.read_text(encoding="utf-8"))
        q_rows_by_fn = {row["function_name"]: row for row in q_op_dict["rows"]}
        assert_eq(
            q_rows_by_fn["unrelated_op"]["operation_id"],
            unrel_row["operation_id"],
            "R1-07 post-quarantine op_dict must NOT renumber unrelated_op",
        )
        assert_eq(
            {r["function_name"]: r["operation_id"] for r in q_op_dict["rows"]},
            {r["function_name"]: r["operation_id"] for r in op_dict["rows"]},
            "R1-07 build-wide op_dict operation_ids stay identical across quarantine filtering",
        )
        unrel_q_ll = extract_llvm_fn(q_ir, "unrelated_op")
        assert_true("sub nsw i64" in unrel_q_ll, f"unrelated_op LLVM IR lost elided sub nsw:\n{unrel_q_ll}")
        assert_true(".with.overflow." not in unrel_q_ll, f"unrelated_op LLVM IR unexpectedly checked:\n{unrel_q_ll}")
        assert_true("keel_trap_with_kind(i32 3," not in unrel_q_ll, f"unrelated_op LLVM IR unexpectedly trapped:\n{unrel_q_ll}")
        passed += 1
        print("[PASS] 15/21 Unrelated proof fact -> remains eligible (+ R1-07 stable operation_id in CBPIR & op_dict)")

        # R1-Finding #5 Negative Test: Renamed quarantined function cannot map -> FAIL CLOSED (0 elisions)!
        renamed_src = td / "reconcile_renamed.kova"
        renamed_src.write_text(PCO_DEMO_RENAMED_SOURCE, encoding="utf-8")
        ren_cbpir = td / "renamed.cbpir"
        ren_ll = td / "renamed.ll"
        r_ren = run_cmd(
            [
                str(kova), "build", str(renamed_src),
                "--use-verified-facts=live",
                f"--quarantine-store={qstore}",
                f"--emit-cbpir={ren_cbpir}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(ren_ll),
            ],
            env=rt_env,
        )
        assert_eq(r_ren.returncode, 0, f"R1-05 renamed build failed: {r_ren.stdout}\n{r_ren.stderr}")
        assert_true("pco-stats: elided=0" in r_ren.stderr, f"R1-05 unmappable quarantine must elide 0 ops:\n{r_ren.stderr}")
        assert_true("could not be mapped" in r_ren.stderr, f"R1-05 expected fail-closed diagnostic:\n{r_ren.stderr}")
        ren_ops = parse_cbpir_ops(ren_cbpir.read_bytes())
        ren_ir = ren_ll.read_text(encoding="utf-8")
        for fn_name in ("renamed_root_op", "consumer_op", "unrelated_op"):
            fops = find_cbpir_fn(ren_ops, fn_name)
            assert_true(all((op["flags"] & CBPIR_FLAG_NO_OVERFLOW) == 0 for op in fops), f"R1-05 CBPIR {fn_name} keeps check")
            fll = extract_llvm_fn(ren_ir, fn_name)
            assert_true(".with.overflow." in fll, f"R1-05 LLVM IR {fn_name} keeps check:\n{fll}")
        print("[PASS] R1-05 Unmappable quarantined function (renamed) fails closed with 0 elisions in CBPIR & LLVM IR")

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

        # ── Case 20 + R1-04: Invalid / rolled-back / empty-pointer / incomplete store -> Fail-closed!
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

        # R1-Finding #4 Negative Tests: Rollback `current` 2->1, empty `current`, missing history!
        rb_store = td / "rollback_store"
        shutil.copytree(qstore, rb_store)
        (rb_store / "current").write_text("1\n", encoding="utf-8")
        r_rb_build = run_cmd(
            [
                str(kova), "build", str(pco_src),
                "--use-verified-facts=live",
                f"--quarantine-store={rb_store}",
                "--emit-llvm",
                "--prove-stats",
                "-o", str(td / "rb.ll"),
            ],
            env=rt_env,
        )
        assert_eq(r_rb_build.returncode, 0, f"R1-04 rollback build failed: {r_rb_build.stderr}")
        assert_true("rollback" in r_rb_build.stderr.lower(), f"R1-04 expected rollback error: {r_rb_build.stderr}")
        assert_true("pco-stats: elided=0" in r_rb_build.stderr, f"R1-04 rollback must elide 0 ops: {r_rb_build.stderr}")
        r_rb_rec = run_cmd([str(kova), "verify", "reconcile", "--quarantine-store", str(rb_store), "--json"])
        assert_eq(r_rb_rec.returncode, 2, f"R1-04 rollback reconcile must fail: {r_rb_rec.stderr}")

        empty_ptr_store = td / "empty_ptr_store"
        shutil.copytree(qstore, empty_ptr_store)
        (empty_ptr_store / "current").write_text("", encoding="utf-8")
        r_ep = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(empty_ptr_store),
            "--ledger", str(ledger_path),
            "--json",
        ])
        assert_eq(r_ep.returncode, 2, f"R1-04 empty current must NOT reinitialize: {r_ep.stdout}\n{r_ep.stderr}")
        assert_eq((empty_ptr_store / "current").read_text(encoding="utf-8"), "", "R1-04 empty current untouched")

        gap_store = td / "gap_store"
        shutil.copytree(qstore, gap_store)
        (gap_store / "generations" / "1" / "manifest.json").unlink()
        r_gap = run_cmd([str(kova), "verify", "reconcile", "--quarantine-store", str(gap_store), "--json"])
        assert_eq(r_gap.returncode, 2, f"R1-04 incomplete history must fail: {r_gap.stderr}")

        # R2-04: Failed commit after staging generations/3 must clean up uncommitted gen dir and NEVER leave head > current!
        fail_commit_store = td / "fail_commit_store"
        shutil.copytree(qstore, fail_commit_store)
        # Keep generations/ & witnesses/ writable (0755) so staging generations/3/* succeeds,
        # while making root dir read-only (0555) so atomic publish of `current` fails!
        (fail_commit_store / ".store.lock").touch(exist_ok=True)
        os.chmod(fail_commit_store / "generations", 0o755)
        if (fail_commit_store / "witnesses").exists():
            os.chmod(fail_commit_store / "witnesses", 0o755)
        os.chmod(fail_commit_store, 0o555)
        try:
            r_fc_store = run_cmd([
                str(kova), "verify", "reconcile",
                "--quarantine-store", str(fail_commit_store),
                "--op-dict", str(op_dict_path),
                "--obs", str(obs_unrel_c),
                "--json",
            ])
        finally:
            os.chmod(fail_commit_store, 0o755)
        assert_eq(r_fc_store.returncode, 2, f"R2-04 failed current publish must fail cleanly: {r_fc_store.stdout}\n{r_fc_store.stderr}")
        assert_true("cannot atomically publish quarantine `current` pointer" in r_fc_store.stderr or "cannot" in r_fc_store.stderr, f"R2-04 expected current publish failure: {r_fc_store.stderr}")
        assert_eq((fail_commit_store / "current").read_text(encoding="utf-8").strip(), "2", "R2-04 current stays 2 after failed commit")
        assert_eq((fail_commit_store / "head").read_text(encoding="utf-8").strip(), "2", "R2-04 head stays 2 after failed commit (never head > current)")
        assert_true(not (fail_commit_store / "generations" / "3").exists(), "R2-04 uncommitted generations/3 cleaned up on write failure")
        # Verify store still loads cleanly at gen 2 after failed commit!
        r_after_fail = run_cmd([
            str(kova), "build", str(pco_src),
            "--use-verified-facts=live",
            f"--quarantine-store={fail_commit_store}",
            "--emit-llvm",
            "--prove-stats",
            "-o", str(td / "after_fail.ll"),
        ], env=rt_env)
        assert_eq(r_after_fail.returncode, 0, f"R2-04 store must still load cleanly after failed commit: {r_after_fail.stderr}")
        assert_true("pco-stats: elided=1" in r_after_fail.stderr, f"R2-04 expected gen-2 elided=1 after rollback cleanup: {r_after_fail.stderr}")
        print("[PASS] R2-04 Store rollback, empty current, incomplete history rejected & failed commit cleans up cleanly")

        # ── Case 16: Same-build recovery receipt -> Reject (exit 12) ─────────
        # First run a concrete R3 replay for BUILD_ID_B bound to preserved_wit_sha & root_row!
        cap_r3_b = write_json(
            td / "cap_r3_build_b.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_B,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
                capture_bundle_path=cap_bundle_b,
                capture_bundle_sha=cap_bundle_b_sha,
            ),
        )
        r_rep_b = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r3_b),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_B}|{correct_digest}"},
        )
        assert_eq(r_rep_b.returncode, 0, f"Build-B R3 replay failed: {r_rep_b.stdout}\n{r_rep_b.stderr}")
        d_rep_b = json.loads(r_rep_b.stdout)
        assert_eq(d_rep_b["capture"]["build_id"], BUILD_ID_B, "Build-B replay build_id")
        assert_eq(d_rep_b["replay"]["witness_digest"], preserved_wit_sha, "Build-B replay witness_digest")
        r3_build_b_report_path = write_json(td / "replay_r3_build_b.json", d_rep_b)

        # Also run R4 reproducing replay on BUILD_ID_B (faulty revision) for blocking test!
        cap_r4_b = write_json(
            td / "cap_r4_build_b.json",
            make_wake_capsule_v2(
                artifact_digest=faulty_digest,
                build_id=BUILD_ID_B,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
                capture_bundle_path=cap_bundle_b,
                capture_bundle_sha=cap_bundle_b_sha,
            ),
        )
        r_rep_r4_b = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r4_b),
                "--fidelity=R4",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={faulty_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_B}|{faulty_digest}"},
        )
        assert_eq(r_rep_r4_b.returncode, 0, f"Build-B R4 replay failed: {r_rep_r4_b.stdout}\n{r_rep_r4_b.stderr}")
        r4_build_b_report_path = write_json(td / "replay_r4_build_b.json", json.loads(r_rep_r4_b.stdout))

        # Bound Build-A R3 replay with witness_digest for Case 16 (passes replay binding,
        # rejected by same-build recovery rule!).
        cap_r3_a_wit = write_json(
            td / "cap_r3_build_a_wit.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_A,
                code_epoch=1,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
                capture_bundle_path=cap_bundle_a,
                capture_bundle_sha=cap_bundle_a_sha,
            ),
        )
        r_rep_a_wit = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r3_a_wit),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_A}|{correct_digest}"},
        )
        assert_eq(r_rep_a_wit.returncode, 0, f"Build-A wit replay failed: {r_rep_a_wit.stdout}\n{r_rep_a_wit.stderr}")
        r3_build_a_wit_report_path = write_json(td / "replay_r3_build_a_wit.json", json.loads(r_rep_a_wit.stdout))

        rec_same = write_json(
            td / "rec_same_build.json",
            make_recovery(
                receipt_id="rec-same-1",
                build_id=BUILD_ID_A,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="same-build-1",
                artifact_digest=correct_digest,
                code_epoch=1,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
            ),
        )
        r_s16 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r3_build_a_wit_report_path),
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
                artifact_digest=correct_digest,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
            ),
        )
        r_s17 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r3_build_b_report_path),
            "--recover", str(rec_stale),
            "--json",
        ])
        assert_eq(r_s17.returncode, 12, f"Case 17 expected exit 12: {r_s17.stdout}\n{r_s17.stderr}")
        d17 = json.loads(r_s17.stdout)
        assert_eq(d17["recoveries"][0]["outcome"], "rejected_stale_receipt", "Case 17 outcome")
        passed += 1
        print("[PASS] 17/21 Stale recovery receipt -> rejected_stale_receipt (exit 12)")

        # ── Case 18 + R1-01: Recovery evidence binding negative tests + valid scoped recovery!
        rec_valid = write_json(
            td / "rec_valid.json",
            make_recovery(
                receipt_id="rec-postfix-ok",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="postfix-ok-2",
                artifact_digest=correct_digest,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
            ),
        )
        # R1-01a: Omitted --replay-report -> REJECTED!
        r_omit = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_omit.returncode, 12, f"R1-01a omitted replay-report must reject: {r_omit.stdout}")
        assert_eq(json.loads(r_omit.stdout)["recoveries"][0]["outcome"], "rejected_missing_replay_evidence", "R1-01a outcome")

        # R1-01b: Build-A replay paired with Build-B receipt -> REJECTED!
        r_mis_b = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--replay-report", str(r3_build_a_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_mis_b.returncode, 12, f"R1-01b build-A replay with build-B receipt must reject: {r_mis_b.stdout}")
        assert_eq(json.loads(r_mis_b.stdout)["recoveries"][0]["outcome"], "rejected_replay_build_mismatch", "R1-01b outcome")

        # R1-01c: Non-concrete R2 replay report -> REJECTED!
        r_mis_r2 = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--replay-report", str(r2_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_mis_r2.returncode, 12, f"R1-01c R2 replay must reject: {r_mis_r2.stdout}")
        assert_eq(json.loads(r_mis_r2.stdout)["recoveries"][0]["outcome"], "rejected_incomplete_replay_evidence", "R1-01c outcome")

        # R1-01d: Build-B R3 replay with WRONG operation_id (unrelated_op) -> REJECTED!
        cap_r3_wrong_op = write_json(
            td / "cap_r3_wrong_op.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_B,
                code_epoch=2,
                operation_id=unrel_row["operation_id"],
                witness_digest=preserved_wit_sha,
                capture_bundle_path=cap_bundle_b,
                capture_bundle_sha=cap_bundle_b_sha,
            ),
        )
        r_wop_rep = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r3_wrong_op),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_B}|{correct_digest}"},
        )
        assert_eq(r_wop_rep.returncode, 0, f"Wrong-op replay failed: {r_wop_rep.stderr}")
        wop_report_path = write_json(td / "replay_r3_wrong_op.json", json.loads(r_wop_rep.stdout))
        r_mis_op = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(wop_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_mis_op.returncode, 12, f"R1-01d wrong operation_id replay must reject: {r_mis_op.stdout}")
        assert_eq(json.loads(r_mis_op.stdout)["recoveries"][0]["outcome"], "rejected_replay_operation_mismatch", "R1-01d outcome")

        # R1-01e: Build-B R3 replay WITHOUT bound witness_digest -> REJECTED!
        cap_r3_no_wit = write_json(
            td / "cap_r3_no_wit.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_B,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                capture_bundle_path=cap_bundle_b,
                capture_bundle_sha=cap_bundle_b_sha,
            ),
        )
        r_nw_rep = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_r3_no_wit),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_B}|{correct_digest}"},
        )
        assert_eq(r_nw_rep.returncode, 0, f"No-wit replay failed: {r_nw_rep.stderr}")
        nw_report_path = write_json(td / "replay_r3_no_wit.json", json.loads(r_nw_rep.stdout))
        r_mis_wit = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(nw_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_mis_wit.returncode, 12, f"R1-01e unbound witness replay must reject: {r_mis_wit.stdout}")
        assert_eq(json.loads(r_mis_wit.stdout)["recoveries"][0]["outcome"], "rejected_replay_witness_mismatch", "R1-01e outcome")

        # R1-01f: R4 replay where bug STILL reproduces -> REJECTED!
        r_blk = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r4_build_b_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_blk.returncode, 12, f"R1-01f replay-reproduced must block recovery: {r_blk.stdout}")
        assert_eq(json.loads(r_blk.stdout)["recoveries"][0]["outcome"], "rejected_replay_reproduced", "R1-01f outcome")

        # R2-01g: Unconditional recovery binding checks — missing artifact_digest, missing code_epoch,
        # omitted --op-dict, and witness belonging to a DIFFERENT quarantined fact!
        rec_no_art = write_json(
            td / "rec_no_art.json",
            make_recovery(
                receipt_id="rec-no-art",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="no-art",
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
            ),
        )
        r_na = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r3_build_b_report_path),
            "--recover", str(rec_no_art),
            "--json",
        ])
        assert_eq(r_na.returncode, 12, f"R2-01g missing artifact_digest must reject: {r_na.stdout}")
        assert_eq(json.loads(r_na.stdout)["recoveries"][0]["outcome"], "rejected_replay_artifact_mismatch", "R2-01g artifact outcome")

        rec_no_ep = write_json(
            td / "rec_no_ep.json",
            make_recovery(
                receipt_id="rec-no-ep",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="no-ep",
                artifact_digest=correct_digest,
                operation_id=root_row["operation_id"],
                witness_digest=preserved_wit_sha,
            ),
        )
        r_ne_rec = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r3_build_b_report_path),
            "--recover", str(rec_no_ep),
            "--json",
        ])
        assert_eq(r_ne_rec.returncode, 12, f"R2-01g missing code_epoch must reject: {r_ne_rec.stdout}")
        assert_eq(json.loads(r_ne_rec.stdout)["recoveries"][0]["outcome"], "rejected_replay_epoch_mismatch", "R2-01g epoch outcome")

        r_no_dict = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--replay-report", str(r3_build_b_report_path),
            "--recover", str(rec_valid),
            "--json",
        ])
        assert_eq(r_no_dict.returncode, 12, f"R2-01g omitted --op-dict must reject: {r_no_dict.stdout}")
        assert_eq(json.loads(r_no_dict.stdout)["recoveries"][0]["outcome"], "rejected_replay_operation_mismatch", "R2-01g no-op-dict outcome")

        # Cross-fact witness test on conc_store (which has witnesses for BOTH root_op and unrelated_op):
        # Supplying unrelated_op's witness_digest to recover root_op MUST FAIL!
        conc_ledger_3 = json.loads((conc_store / "generations" / "3" / "ledger.json").read_text(encoding="utf-8"))
        unrel_wit_sha = next(
            w["raw_witness_sha256"]
            for w in conc_ledger_3["preserved_witnesses"]
            if w["witness_id"] == "wit-unrel-conc"
        )
        cap_wrong_wit = write_json(
            td / "cap_r3_wrong_fact_wit.json",
            make_wake_capsule_v2(
                artifact_digest=correct_digest,
                build_id=BUILD_ID_B,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=unrel_wit_sha,
                capture_bundle_path=cap_bundle_b,
                capture_bundle_sha=cap_bundle_b_sha,
            ),
        )
        r_ww_rep = run_cmd(
            [
                str(kova), "obs", "replay", str(cap_wrong_wit),
                "--fidelity=R3",
                f"--adapter={WAKE_ADAPTER_ID}",
                f"--sut-artifact={correct_wake_exe}",
                "--json",
            ],
            env={"KOVA_REPLAY_WAKE_REGISTRY": f"{WAKE_ADAPTER_ID}|{BUILD_ID_B}|{correct_digest}"},
        )
        assert_eq(r_ww_rep.returncode, 0, f"Wrong-fact-wit replay failed: {r_ww_rep.stderr}")
        ww_report_path = write_json(td / "replay_r3_wrong_fact_wit.json", json.loads(r_ww_rep.stdout))
        rec_wrong_wit = write_json(
            td / "rec_wrong_fact_wit.json",
            make_recovery(
                receipt_id="rec-wrong-wit",
                build_id=BUILD_ID_B,
                target_fact_ids=[root_row["fact_id"], cons_row["fact_id"]],
                target_functions=["root_op", "consumer_op"],
                salt="wrong-wit",
                artifact_digest=correct_digest,
                code_epoch=2,
                operation_id=root_row["operation_id"],
                witness_digest=unrel_wit_sha,
            ),
        )
        r_xw = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(conc_store),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(ww_report_path),
            "--recover", str(rec_wrong_wit),
            "--json",
        ])
        assert_eq(r_xw.returncode, 12, f"R2-01g cross-fact witness must reject: {r_xw.stdout}")
        assert_eq(json.loads(r_xw.stdout)["recoveries"][0]["outcome"], "rejected_replay_witness_mismatch", "R2-01g cross-fact witness outcome")
        print("[PASS] R2-01 Unconditional recovery binding (artifact, epoch, op-dict, target-specific witness) verified")

        # Now recover with valid post-fix receipt + bound Build-B R3 non-reproducing concrete replay report!
        r_rec = run_cmd([
            str(kova), "verify", "reconcile",
            "--quarantine-store", str(qstore),
            "--op-dict", str(op_dict_path),
            "--replay-report", str(r3_build_b_report_path),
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
        print("[PASS] 18/21 Valid post-fix receipt + bound Build-B R3 replay -> scoped recovery + CBPIR/LLVM restoration")

        # ── R1-Finding #8: Real Canary & Shadow Runtime Telemetry, Budget Exhaustion, & SHADOW_DIVERGENCE!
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
            assert_true("@kova_obs_shadow_observe_i64(" in fll, f"Canary LLVM IR {fn_name} calls runtime observer:\n{fll}")

        # Build & EXECUTE real shadow native binary to verify runtime sampling, budget exhaustion (0x1205),
        # and SHADOW_DIVERGENCE (0x1204) feeding straight into `kova verify reconcile`!
        shadow_exe = td / "demo_shadow"
        r_sh = run_cmd(
            [
                str(kova), "build", "--release", str(pco_src),
                "--use-verified-facts=live",
                "--obs-check-mode=shadow",
                "-o", str(shadow_exe),
            ],
            env=rt_env,
        )
        assert_eq(r_sh.returncode, 0, f"Shadow binary build failed: {r_sh.stdout}\n{r_sh.stderr}")

        # Run 1: Verify bounded ShadowWindow budget exhaustion (0x1205) over 900 op calls!
        ev_budget_file = td / "shadow_budget.jsonl"
        r_sh_run1 = run_cmd(
            [str(shadow_exe)],
            env={
                "KOVA_OBS_CHECK_EVENTS_FILE": str(ev_budget_file),
                "KOVA_OBS_SHADOW_SAMPLE_EVERY_N": "1",
            },
        )
        assert_eq(r_sh_run1.returncode, 0, f"Shadow binary execution 1 failed: {r_sh_run1.stderr}")
        budget_events = [json.loads(ln) for ln in ev_budget_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        pass_events = [e for e in budget_events if e["check_outcome"] == 0x1201]
        exhausted_events = [e for e in budget_events if e["check_outcome"] == 0x1205]
        assert_true(len(pass_events) > 0, f"Shadow runtime must emit CHECK_PASS (0x1201) events: {budget_events[:5]}")
        assert_true(len(pass_events) <= 256, f"ShadowWindow must enforce <= 256 samples/window, got {len(pass_events)}")
        assert_true(len(exhausted_events) >= 1, f"ShadowWindow must emit CHECK_BUDGET_EXHAUSTED (0x1205): {budget_events[-5:]}")

        # Run 2: Verify real SHADOW_DIVERGENCE (0x1204) emitted by compiled shadow binary
        # binds cleanly through obs_binding and quarantines root_op!
        ev_div_file = td / "shadow_div.jsonl"
        r_sh_run2 = run_cmd(
            [str(shadow_exe)],
            env={
                "KOVA_OBS_CHECK_EVENTS_FILE": str(ev_div_file),
                "KOVA_OBS_SHADOW_SAMPLE_EVERY_N": "1",
                "KOVA_OBS_SHADOW_FORCE_DIVERGE_OP": str(root_row["operation_id"]),
            },
        )
        assert_eq(r_sh_run2.returncode, 0, f"Shadow binary execution 2 failed: {r_sh_run2.stderr}")
        div_events = [
            json.loads(ln)
            for ln in ev_div_file.read_text(encoding="utf-8").splitlines()
            if ln.strip() and json.loads(ln)["check_outcome"] == 0x1204
        ]
        assert_true(len(div_events) >= 1, "Shadow binary must emit SHADOW_DIVERGENCE (0x1204)")
        rt_div = div_events[0]
        rt_div_obs = write_json(
            td / "rt_shadow_divergence_obs.json",
            {
                "schema": "kova.obs.verify.observation.v1",
                "observation_id": "obs-rt-shadow-div",
                "operation_id": rt_div["operation_id"],
                "capture_digest": hashlib.sha256(b"rt-shadow-capture").hexdigest(),
                "witness_event": rt_div["witness_event"],
                "check_kind": rt_div["check_kind"],
                "check_outcome": rt_div["check_outcome"],
                "premise_known_mask": rt_div["premise_known_mask"],
                "premise_pass_mask": rt_div["premise_pass_mask"],
                "ticket": rt_div["ticket"],
                "attempt": rt_div["attempt"],
                "code_epoch": 1,
                "identity_valid": rt_div["identity_valid"],
                "build_id": BUILD_ID_A,
                "build_generation": "gen-1",
                "spec_version": "spec-v1",
                "rule_version": "rule-v1",
                "impl_version": "impl-v1",
                "model_id": "bv64-exact",
                "model_version": "model-v1",
                "platform": "arm64-apple-darwin",
                "witness": {"witness_id": "wit-rt-shadow-div", "build_id": BUILD_ID_A, "fn": "root_op"},
            },
        )
        r_div_rec = run_cmd([
            str(kova), "verify", "reconcile",
            "--ledger", str(ledger_path),
            "--op-dict", str(op_dict_path),
            "--obs", str(rt_div_obs),
            "--json",
        ])
        assert_eq(r_div_rec.returncode, 12, f"R1-08 SHADOW_DIVERGENCE must quarantine (exit 12): {r_div_rec.stdout}\n{r_div_rec.stderr}")
        d_div = json.loads(r_div_rec.stdout)
        assert_eq(d_div["verdict"], "QUARANTINED", "R1-08 SHADOW_DIVERGENCE verdict")
        assert_eq(d_div["summary"]["quarantined_direct"], 1, "R1-08 SHADOW_DIVERGENCE direct quarantine")

        # Run 3 (R2-08): Genuine out-of-bounds (idx=5 >= len=4) AND genuine signed i64 overflow
        # (INT64_MAX + 1) trigger REAL SHADOW_DIVERGENCE (0x1204) with ZERO env fault injection!
        real_div_src = td / "real_div_probe.kova"
        real_div_src.write_text(REAL_DIVERGENCE_PROBE_SOURCE, encoding="utf-8")
        real_div_exe = td / "real_div_probe"
        r_rd_bld = run_cmd([str(kova), "build", "--release", str(real_div_src), "-o", str(real_div_exe)], env=rt_env)
        assert_eq(r_rd_bld.returncode, 0, f"R2-08 real divergence probe build failed: {r_rd_bld.stderr}")
        ev_real_div = td / "real_div_events.jsonl"
        r_rd_run = run_cmd(
            [str(real_div_exe)],
            env={
                "KOVA_OBS_CHECK_EVENTS_FILE": str(ev_real_div),
                "KOVA_OBS_SHADOW_SAMPLE_EVERY_N": "1",
            },
        )
        assert_eq(r_rd_run.returncode, 0, f"R2-08 real divergence probe failed: {r_rd_run.stderr}")
        real_divs = [json.loads(ln) for ln in ev_real_div.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert_eq(len(real_divs), 2, f"R2-08 expected 2 genuine divergence events: {real_divs}")
        assert_eq(real_divs[0]["check_kind"], 2, "R2-08 bounds check_kind == 2")
        assert_eq(real_divs[0]["check_outcome"], 0x1204, "R2-08 genuine OOB emits SHADOW_DIVERGENCE (0x1204)")
        assert_eq(real_divs[1]["check_kind"], 1, "R2-08 arith check_kind == 1")
        assert_eq(real_divs[1]["check_outcome"], 0x1204, "R2-08 genuine overflow emits SHADOW_DIVERGENCE (0x1204)")
        print(
            f"[PASS] R2-08 Real shadow/canary runtime hooks: {len(pass_events)} CHECK_PASS, "
            f"{len(exhausted_events)} BUDGET_EXHAUSTED (0x1205), genuine OOB + overflow SHADOW_DIVERGENCE (0x1204) -> QUARANTINED"
        )

    assert_eq(passed, 21, "Total §30 cases executed")
    print(f"OBS-S7 reconciliation suite: ALL {passed}/21 §30 cases + ALL 10 R1 hardening checks PASSED!")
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
