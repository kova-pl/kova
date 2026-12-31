#!/usr/bin/env python3
"""End-to-end CLI, JSON, Agent, Text & real Z3/KOBS tests for KOV-1906 (RFC 0053 + R22/R23).

Verifies Proof-vs-OBS conflict detection, 4-way classification, scoped quarantine
with cycle-safe transitive consumer isolation and zero collateral blast radius,
verbatim counterexample/OBS causal witness retention, KOV-1903 raw evidence
preservation, KOV-1827 honesty invariants, KOV-1879 build identity & KOBS v2
header validation, R22 rule-vs-impl & generation coexistence, R23 premise vs
true-conflict vs spec-change separation (blocking auto-inheritance), and
strict fail-closed post-fix recovery gating.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = ROOT / "tests/fixtures/verify_obs_conflict/v1"
BASE_LEDGER_PATH = FIXTURE_DIR / "base_ledger_v1.json"
CORPUS_PATH = FIXTURE_DIR / "conflict_corpus_v1.json"

BUILD_ID_A_BYTES = bytes(range(1, 17))
BUILD_ID_A_HEX = BUILD_ID_A_BYTES.hex()  # "0102030405060708090a0b0c0d0e0f10"
BUILD_ID_B_BYTES = bytes(range(17, 33))
BUILD_ID_B_HEX = BUILD_ID_B_BYTES.hex()  # "1112131415161718191a1b1c1d1e1f20"


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        "build/kov1906/kova.exe",
        "build/kov1906/kova",
        "build/local-dev/kova",
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/stage1-bin/kova",
        "build/linux-x64-release/kova",
        "build/kova",
        "build/kova.exe",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


def make_kobs_v2(
    *,
    build_id: bytes = BUILD_ID_A_BYTES,
    build_id_kind: int = 2,
    registry_version: int = 2,
    slot_count: int = 16,
    next_seq: int = 3,
    dropped_events: int = 0,
    clock_kind: int = 1,
    flags: int = 1,
    worker_id: int = 7,
) -> bytes:
    """Construct a valid deterministic KOBS v2.0 binary recording matching kova_obs_core."""
    data = bytearray(128 + slot_count * 32)
    struct.pack_into(
        "<4sBBHHBBI",
        data,
        0,
        b"KOBS",
        2,
        0,
        128,
        1,
        build_id_kind,
        len(build_id),
        registry_version,
    )
    data[24 : 24 + len(build_id)] = build_id
    struct.pack_into("<QQ", data, 56, 1_000_000_000, next_seq)
    struct.pack_into("<IIQHHI", data, 104, worker_id, slot_count, dropped_events, 32, clock_kind, flags)
    return bytes(data)


def make_witness(
    *,
    witness_id: str = "wit-orders-slot-oob-001",
    build_id: str = BUILD_ID_A_HEX,
    build_generation: str = "gen-1",
    bundle: str = "capture_a.kobs",
    seq: int = 42,
    event_id: int = 42,
    event: str = "contract_violation",
    task_id: int = 101,
    task_generation: int = 3,
    resource_id: int = 9001,
    resource_generation: int = 7,
    wait_gen: int = 7,
    site_id: int = 204,
    loc: str = "orders/book.kova:42:5",
    fn: str = "orders::reserve_slot",
    bindings: list[dict] | None = None,
) -> dict:
    return {
        "witness_id": witness_id,
        "bundle": bundle,
        "build_id": build_id,
        "build_generation": build_generation,
        "seq": seq,
        "event_id": event_id,
        "event": event,
        "task_id": task_id,
        "task_generation": task_generation,
        "resource_id": resource_id,
        "resource_generation": resource_generation,
        "wait_gen": wait_gen,
        "site_id": site_id,
        "loc": loc,
        "fn": fn,
        "bindings": bindings if bindings is not None else [
            {"name": "qty", "type": "i64", "value": "100"},
            {"name": "cap", "type": "i64", "value": "64"},
            {"name": "slot_index", "type": "i64", "value": "64"},
        ],
    }


def make_obs(
    *,
    observation_id: str = "obs-001",
    fact_id: str = "fact:orders::reserve_slot",
    build_id: str = BUILD_ID_A_HEX,
    build_generation: str = "gen-1",
    spec_version: str = "spec-v1",
    rule_version: str = "rule-v1",
    impl_version: str = "impl-v1",
    model_id: str = "bv64-slot-model",
    model_version: str = "model-v1",
    platform: str = "x86_64-linux",
    input_domain: str = "qty > 0 && qty <= 1000 && cap > 0",
    in_proof_domain: bool = True,
    business_goal_changed: bool = False,
    violation_observed: bool = True,
    premise_status: str = "satisfied",
    unsatisfied_premises: list[str] | None = None,
    probe_complete: bool = True,
    coverage: str = "complete",
    confidence: str = "high",
    dropped_events: int = 0,
    lost_events: int = 0,
    missing_probe_sites: list[str] | None = None,
    broken_causal_edges: int = 0,
    missing_wakeup: bool = False,
    clock_drift_detected: bool = False,
    kobs_path: str = "",
    witness: dict | None = None,
) -> dict:
    doc = {
        "schema": "kova.obs.verify.observation.v1",
        "observation_id": observation_id,
        "fact_id": fact_id,
        "build_id": build_id,
        "build_generation": build_generation,
        "spec_version": spec_version,
        "rule_version": rule_version,
        "impl_version": impl_version,
        "model_id": model_id,
        "model_version": model_version,
        "platform": platform,
        "input_domain": input_domain,
        "in_proof_domain": in_proof_domain,
        "business_goal_changed": business_goal_changed,
        "violation_observed": violation_observed,
        "premise_status": premise_status,
        "unsatisfied_premises": unsatisfied_premises or [],
        "probe_complete": probe_complete,
        "coverage": coverage,
        "confidence": confidence,
        "dropped_events": dropped_events,
        "lost_events": lost_events,
        "missing_probe_sites": missing_probe_sites or [],
        "broken_causal_edges": broken_causal_edges,
        "missing_wakeup": missing_wakeup,
        "clock_drift_detected": clock_drift_detected,
        "witness": witness if witness is not None else make_witness(build_id=build_id, build_generation=build_generation),
    }
    if kobs_path:
        doc["kobs_path"] = kobs_path
    return doc


def compute_receipt_integrity(
    *,
    verdict: str = "PROVED",
    status: str = "proved",
    exit_code: int = 0,
    functions: int = 1,
    goals_total: int = 2,
    goals_proved: int = 2,
    goals_failed: int = 0,
    goals_timeout: int = 0,
    goals_unknown: int = 0,
    goals_unsupported: int = 0,
    goals_emitted: int = 0,
    goals_infra_error: int = 0,
    skipped_targets: int = 0,
    trusted_premise_count: int = 0,
    builtin_assume_count: int = 0,
    target_functions: list[str] | None = None,
    salt: str = "postfix-v2",
) -> dict:
    """Build a cryptographically valid kova.verify.receipt.v1 object matching verify_receipt.kova."""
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
        f"exit_code={exit_code}\nfunctions={functions}\ngoals_total={goals_total}\n"
        f"goals_proved={goals_proved}\ngoals_failed={goals_failed}\n"
        f"goals_timeout={goals_timeout}\ngoals_unknown={goals_unknown}\n"
        f"goals_unsupported={goals_unsupported}\ngoals_emitted={goals_emitted}\n"
        f"goals_infra_error={goals_infra_error}\nskipped_targets={skipped_targets}\n"
        f"trusted_premise_count={trusted_premise_count}\n"
        f"builtin_assume_count={builtin_assume_count}\n"
        f"invalidation_digest={inv_d}"
    )
    rd = hashlib.sha256(rd_payload.encode()).hexdigest()
    doc = {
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
            "functions": functions,
            "goals_total": goals_total,
            "goals_proved": goals_proved,
            "goals_failed": goals_failed,
            "goals_timeout": goals_timeout,
            "goals_unknown": goals_unknown,
            "goals_unsupported": goals_unsupported,
            "goals_emitted": goals_emitted,
            "goals_infra_error": goals_infra_error,
            "skipped_targets": skipped_targets,
            "trusted_premise_count": trusted_premise_count,
            "builtin_assume_count": builtin_assume_count,
        },
    }
    if target_functions is not None:
        doc["scope"] = {"target_functions": target_functions}
    return doc


def compute_receipt_integrity_v2(
    *,
    verdict: str = "PROVED",
    status: str = "proved",
    exit_code: int = 0,
    functions: int = 1,
    goals_total: int = 2,
    goals_proved: int = 2,
    goals_failed: int = 0,
    goals_timeout: int = 0,
    goals_unknown: int = 0,
    goals_unsupported: int = 0,
    goals_emitted: int = 0,
    goals_infra_error: int = 0,
    skipped_targets: int = 0,
    trusted_premise_count: int = 0,
    builtin_assume_count: int = 0,
    target_functions: list[str] | None = None,
    salt: str = "postfix-v2-tcb",
    kernel_version: str = "kova-verify-kernel-v1",
) -> dict:
    """Build a cryptographically valid v2 kova.verify.receipt.v1 object (receipt_integrity:v2)."""
    doc = compute_receipt_integrity(
        verdict=verdict,
        status=status,
        exit_code=exit_code,
        functions=functions,
        goals_total=goals_total,
        goals_proved=goals_proved,
        goals_failed=goals_failed,
        goals_timeout=goals_timeout,
        goals_unknown=goals_unknown,
        goals_unsupported=goals_unsupported,
        goals_emitted=goals_emitted,
        goals_infra_error=goals_infra_error,
        skipped_targets=skipped_targets,
        trusted_premise_count=trusted_premise_count,
        builtin_assume_count=builtin_assume_count,
        target_functions=target_functions,
        salt=salt,
    )
    inv_d = doc["invalidation"]["invalidation_digest"]
    te_payload = (
        f"tcb_evidence:v1\nkernel_version={kernel_version}\n"
        f"used_axioms_count=0\nunused_axioms_excluded=1\n"
        f"debug_runtime_guards_do_not_prove=1\n"
        f"fp_goals_total={goals_total}\nfp_goals_proved={goals_proved}\n"
        f"fp_goals_failed={goals_failed}\nfp_goals_timeout={goals_timeout}\n"
        f"fp_goals_unknown={goals_unknown}\nfp_goals_unsupported={goals_unsupported}\n"
        f"fp_goals_emitted={goals_emitted}\nfp_mode_a_targets={functions}\n"
        f"fp_mode_b_targets=0\nfp_unverified_targets=0\n"
        f"[used_axioms]\n[trusted_entry_points]\n[debug_runtime_guards]\n[targets]"
    )
    te_dig = hashlib.sha256(te_payload.encode()).hexdigest()
    rd_v2_payload = (
        f"receipt_integrity:v2\nverdict={verdict}\nstatus={status}\n"
        f"exit_code={exit_code}\nfunctions={functions}\ngoals_total={goals_total}\n"
        f"goals_proved={goals_proved}\ngoals_failed={goals_failed}\n"
        f"goals_timeout={goals_timeout}\ngoals_unknown={goals_unknown}\n"
        f"goals_unsupported={goals_unsupported}\ngoals_emitted={goals_emitted}\n"
        f"goals_infra_error={goals_infra_error}\nskipped_targets={skipped_targets}\n"
        f"trusted_premise_count={trusted_premise_count}\n"
        f"builtin_assume_count={builtin_assume_count}\n"
        f"invalidation_digest={inv_d}\n"
        f"tcb_evidence_digest={te_dig}"
    )
    doc["receipt_digest"] = hashlib.sha256(rd_v2_payload.encode()).hexdigest()
    doc["tcb"] = {
        "kernel_version": kernel_version,
        "used_axioms_count": 0,
        "unused_axioms_excluded": True,
        "used_axioms": [],
        "trusted_entry_points": [],
    }
    doc["evidence"] = {
        "debug_runtime_guards_do_not_prove": True,
        "debug_runtime_guards": [],
        "formal_proof": {
            "goals_total": goals_total,
            "goals_proved": goals_proved,
            "goals_failed": goals_failed,
            "goals_timeout": goals_timeout,
            "goals_unknown": goals_unknown,
            "goals_unsupported": goals_unsupported,
            "goals_emitted": goals_emitted,
            "mode_a_targets": functions,
            "mode_b_targets": 0,
            "unverified_targets": 0,
        },
    }
    doc["targets"] = []
    return doc


def make_recovery(
    *,
    receipt_id: str = "rec-postfix-v2",
    build_id: str = BUILD_ID_B_HEX,
    build_generation: str = "gen-2",
    spec_version: str = "spec-v1",
    rule_version: str = "rule-v1",
    impl_version: str = "impl-v1",
    model_id: str = "bv64-slot-model",
    model_version: str = "model-v1",
    target_fact_ids: list[str] | None = None,
    target_functions: list[str] | None = None,
    receipt_fresh: bool = True,
    stale_reasons: list[str] | None = None,
    verify_receipt: dict | None = None,
    salt: str = "postfix-v2",
) -> dict:
    vr = verify_receipt if verify_receipt is not None else compute_receipt_integrity(
        target_functions=target_functions,
        salt=salt,
    )
    return {
        "schema": "kova.verify.recovery.v1",
        "receipt_id": receipt_id,
        "build_id": build_id,
        "build_generation": build_generation,
        "spec_version": spec_version,
        "rule_version": rule_version,
        "impl_version": impl_version,
        "model_id": model_id,
        "model_version": model_version,
        "receipt_fresh": receipt_fresh,
        "stale_reasons": stale_reasons or [],
        "target_fact_ids": target_fact_ids if target_fact_ids is not None else [
            "fact:orders::reserve_slot",
            "fact:orders::commit_batch",
            "fact:orders::settle_ledger",
            "fact:orders::diamond_audit",
        ],
        "fix_commit": "deadbeef1234",
        "reviewer_note": "Post-fix verification on build_id B after slot cap off-by-one patch",
        "verify_receipt": vr,
    }


class TestKov1906VerifyObsConflict(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
        cls.base_ledger = json.loads(BASE_LEDGER_PATH.read_text(encoding="utf-8"))

    def run_kova(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [str(self.kova), *args],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )

    def write_json(self, directory: Path, name: str, data: dict) -> Path:
        p = directory / name
        p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return p

    def fact_map(self, doc: dict) -> dict[str, dict]:
        return {f["fact_id"]: f for f in doc["facts"]}

    # ── 1. Help & CLI Validation ──────────────────────────────────────────────

    def test_01_help_and_cli_error_guards(self) -> None:
        r_help = self.run_kova(["verify", "--help"])
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        self.assertIn("reconcile", r_help.stdout)

        r_rec_help = self.run_kova(["verify", "reconcile", "--help"])
        self.assertEqual(r_rec_help.returncode, 0, r_rec_help.stderr)
        for token in (
            "--ledger",
            "--receipt",
            "--facts",
            "--obs",
            "--kobs",
            "--recover",
            "--out-ledger",
            "--emit-effective-facts",
            "QUARANTINED",
            "RECOVERY_REJECTED",
            "12",
        ):
            self.assertIn(token, r_rec_help.stdout)

        # Missing required input -> exit 2
        r_missing = self.run_kova(["verify", "reconcile", "--json"])
        self.assertEqual(r_missing.returncode, 2)

        # Conflicting --json and --format=agent -> exit 2
        r_conflict_fmt = self.run_kova(["verify", "reconcile", "--json", "--format=agent", "--ledger", str(BASE_LEDGER_PATH)])
        self.assertEqual(r_conflict_fmt.returncode, 2)

        # Duplicate JSON key in observation -> fail-closed exit 2
        with tempfile.TemporaryDirectory() as tmp:
            dup = Path(tmp) / "dup_obs.json"
            dup.write_text(
                '{"schema":"kova.obs.verify.observation.v1","fact_id":"fact:orders::reserve_slot",'
                '"violation_observed":true,"violation_observed":false}\n',
                encoding="utf-8",
            )
            r_dup = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(dup), "--json"])
            self.assertEqual(r_dup.returncode, 2)
            self.assertIn("duplicate JSON key", r_dup.stderr)

            # Negative dropped_events in observation -> fail-closed exit 2
            neg_obs = self.write_json(Path(tmp), "neg_obs.json", make_obs(dropped_events=-1))
            r_neg = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(neg_obs), "--json"])
            self.assertEqual(r_neg.returncode, 2)
            self.assertIn("non-negative", r_neg.stderr)

            # Wrapper vs embedded verify_receipt verdict conflict (regardless of key order) -> fail-closed exit 2
            smuggled_vr = compute_receipt_integrity(verdict="FAILED", status="failed", exit_code=10, goals_proved=1, goals_failed=1, salt="smug")
            smuggled = {
                "schema": "kova.verify.recovery.v1",
                "verify_receipt": smuggled_vr,
                "verdict": "PROVED",
                "status": "proved",
                "build_id": BUILD_ID_B_HEX,
                "target_fact_ids": ["fact:orders::reserve_slot"],
            }
            smug_p = self.write_json(Path(tmp), "smuggled_rec.json", smuggled)
            r_smug = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--recover", str(smug_p), "--json"])
            self.assertEqual(r_smug.returncode, 2)
            self.assertIn("conflicting", r_smug.stderr)

    # ── 2. Scenario (a): Same-Build Contradiction -> Scoped Quarantine ────────

    def test_02_same_build_contradiction_scoped_quarantine_and_verbatim_witness(self) -> None:
        scenario = next(s for s in self.corpus["scenarios"] if s["id"] == "same_build_contradiction")
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            kobs_file = td / "capture_a.kobs"
            kobs_file.write_bytes(make_kobs_v2(build_id=BUILD_ID_A_BYTES, dropped_events=0, next_seq=3))

            witness_obj = make_witness(build_id=BUILD_ID_A_HEX, bundle="capture_a.kobs")
            obs_doc = make_obs(
                observation_id="obs-true-conflict-1",
                fact_id="fact:orders::reserve_slot",
                build_id=BUILD_ID_A_HEX,
                violation_observed=True,
                premise_status="satisfied",
                probe_complete=True,
                coverage="complete",
                confidence="high",
                witness=witness_obj,
            )
            obs_path = self.write_json(td, "obs_conflict.json", obs_doc)
            out_ledger = td / "quarantined_ledger.json"
            eff_facts = td / "effective_facts.json"

            # JSON format
            res = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(BASE_LEDGER_PATH),
                "--obs", str(obs_path),
                "--kobs", str(kobs_file),
                "--out-ledger", str(out_ledger),
                "--emit-effective-facts", str(eff_facts),
                "--json",
            ])
            self.assertEqual(res.returncode, scenario["expected_exit_code"], f"stdout={res.stdout}\nstderr={res.stderr}")
            doc = json.loads(res.stdout)
            self.assertEqual(doc["schema"], "kova.verify.conflict.v1")
            self.assertEqual(doc["verdict"], "QUARANTINED")
            self.assertEqual(doc["status"], "quarantined")
            self.assertFalse(doc["proved"])
            self.assertFalse(doc["obs_may_claim_proved"])
            self.assertTrue(doc["runtime_protections_intact"])

            self.assertEqual(len(doc["decisions"]), 1)
            dec = doc["decisions"][0]
            self.assertEqual(dec["classification"], "same_build_contradiction")
            self.assertEqual(dec["conflict_bucket"], "true_conflict")
            self.assertTrue(dec["is_soundness_contradiction"])
            self.assertTrue(dec["quarantine_triggered"])
            self.assertEqual(dec["directly_isolated_facts"], scenario["expected_direct_isolated"])
            self.assertEqual(dec["transitively_isolated_consumers"], scenario["expected_transitive_isolated"])
            self.assertEqual(dec["unaffected_active_facts"], scenario["expected_unaffected_active"])

            # Verify exact blast radius & zero collateral damage on unrelated facts
            fmap = self.fact_map(doc)
            self.assertEqual(fmap["fact:orders::reserve_slot"]["status"], "quarantined_direct")
            self.assertFalse(fmap["fact:orders::reserve_slot"]["strong_guarantee_allowed"])
            self.assertTrue(fmap["fact:orders::reserve_slot"]["runtime_protections_intact"])
            self.assertEqual(
                fmap["fact:orders::reserve_slot"]["runtime_protections"],
                ["bounds_check", "gen_check", "panic_guard"],
            )
            # RFC 0053 R3: already-published optimization explicitly flagged for rollback
            self.assertIn(
                "pco:elide_bounds:orders::reserve_slot:L42",
                fmap["fact:orders::reserve_slot"]["rollback_required_optimizations"],
            )

            for consumer_id in scenario["expected_transitive_isolated"]:
                cf = fmap[consumer_id]
                self.assertEqual(cf["status"], "quarantined_transitive", consumer_id)
                self.assertFalse(cf["strong_guarantee_allowed"], consumer_id)
                self.assertTrue(cf["runtime_protections_intact"], consumer_id)
                self.assertEqual(cf["quarantine_roots"], ["fact:orders::reserve_slot"], consumer_id)

            for unrelated_id in ("fact:billing::calc_tax", "fact:billing::emit_invoice"):
                uf = fmap[unrelated_id]
                self.assertEqual(uf["status"], "active", unrelated_id)
                self.assertTrue(uf["strong_guarantee_allowed"], unrelated_id)
                self.assertEqual(uf["quarantine_roots"], [], unrelated_id)
                self.assertEqual(uf["rollback_required_optimizations"], [], unrelated_id)

            # Verify verbatim witness preservation + SHA-256 integrity
            self.assertEqual(len(doc["preserved_witnesses"]), 1)
            pw = doc["preserved_witnesses"][0]
            self.assertEqual(pw["witness_id"], witness_obj["witness_id"])
            self.assertEqual(pw["raw_witness"], witness_obj)
            self.assertEqual(pw["seq"], 42)
            self.assertEqual(pw["task_id"], 101)
            self.assertEqual(pw["task_generation"], 3)
            self.assertEqual(pw["resource_id"], 9001)
            self.assertEqual(pw["resource_generation"], 7)
            self.assertEqual(pw["wait_gen"], 7)
            self.assertEqual(pw["raw_witness_sha256"], dec["witness_sha256"])

            # Verify effective Mode-A facts stripped ALL quarantined facts while keeping unrelated facts intact!
            eff_doc = json.loads(eff_facts.read_text(encoding="utf-8"))
            self.assertEqual(eff_doc["schema"], "kova.verify.facts.v1")
            self.assertTrue(eff_doc["mode_a_only"])
            eff_fns = sorted(fn["function"] for fn in eff_doc["functions"])
            self.assertEqual(eff_fns, ["billing::calc_tax", "billing::emit_invoice"])

            # Verify Agent & Text formats match JSON verdicts identically
            r_agent = self.run_kova([
                "verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH),
                "--obs", str(obs_path), "--kobs", str(kobs_file), "--format=agent",
            ])
            self.assertEqual(r_agent.returncode, 12, r_agent.stderr)
            adoc = json.loads(r_agent.stdout)
            self.assertEqual(adoc["schema"], "kova.verify.conflict.agent.v1")
            self.assertEqual(adoc["verdict"], "QUARANTINED")
            self.assertFalse(adoc["proved"])
            self.assertFalse(adoc["obs_may_claim_proved"])
            self.assertEqual(adoc["quarantined_direct"], 1)
            self.assertEqual(adoc["quarantined_transitive"], 3)
            self.assertEqual(adoc["preserved_witnesses"], 1)

            r_text = self.run_kova([
                "verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH),
                "--obs", str(obs_path), "--kobs", str(kobs_file), "--format=text",
            ])
            self.assertEqual(r_text.returncode, 12, r_text.stderr)
            self.assertIn("[same_build_contradiction]", r_text.stdout)
            self.assertIn("QUARANTINED", r_text.stdout)
            self.assertIn("runtime_protections_intact=true", r_text.stdout)

    # ── 3. Cycle-Safe Transitive Consumer Isolation ───────────────────────────

    def test_03_cycle_safe_transitive_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cyclic_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "A", "function": "fn_a", "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX, "depends_on": [], "consumers": ["B"],
                        "runtime_protections": ["guard_a"], "status": "active",
                    },
                    {
                        "fact_id": "B", "function": "fn_b", "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX, "depends_on": ["A", "C"],
                        "runtime_protections": ["guard_b"], "status": "active",
                    },
                    {
                        "fact_id": "C", "function": "fn_c", "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX, "depends_on": ["B"],
                        "runtime_protections": ["guard_c"], "status": "active",
                    },
                    {
                        "fact_id": "U", "function": "fn_u", "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX, "depends_on": [],
                        "runtime_protections": ["guard_u"], "status": "active",
                    },
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp = self.write_json(td, "cyclic_ledger.json", cyclic_ledger)
            op = self.write_json(
                td,
                "obs_a.json",
                make_obs(
                    observation_id="obs-cycle-a",
                    fact_id="A",
                    build_id=BUILD_ID_A_HEX,
                    spec_version="",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    platform="",
                    input_domain="",
                    violation_observed=True,
                ),
            )
            res = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--obs", str(op), "--json"])
            self.assertEqual(res.returncode, 12, res.stderr)
            doc = json.loads(res.stdout)
            fmap = self.fact_map(doc)
            self.assertEqual(fmap["A"]["status"], "quarantined_direct")
            self.assertEqual(fmap["B"]["status"], "quarantined_transitive")
            self.assertEqual(fmap["C"]["status"], "quarantined_transitive")
            self.assertEqual(fmap["U"]["status"], "active")
            self.assertTrue(fmap["U"]["strong_guarantee_allowed"])

    # ── 4. Scenario (b): Cross-Build / Stale-Build Coexistence ────────────────

    def test_04_cross_build_and_stale_generation_coexist_without_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # 4a: Different build_id (with real KOBS v2 binary carrying BUILD_ID_B!)
            kobs_b = td / "capture_b.kobs"
            kobs_b.write_bytes(make_kobs_v2(build_id=BUILD_ID_B_BYTES))
            obs_b = self.write_json(
                td,
                "obs_cross_build.json",
                make_obs(
                    observation_id="obs-stale-build-b",
                    fact_id="fact:orders::reserve_slot",
                    build_id="",  # auto-extracted from real capture_b.kobs!
                    build_generation="gen-2",
                    violation_observed=True,
                    kobs_path=str(kobs_b),
                    witness=make_witness(witness_id="wit-build-b", build_id=BUILD_ID_B_HEX, build_generation="gen-2"),
                ),
            )
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(obs_b), "--json"])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            doc = json.loads(res.stdout)
            self.assertEqual(doc["verdict"], "COEXIST")
            self.assertEqual(doc["summary"]["quarantined_total"], 0)
            dec = doc["decisions"][0]
            self.assertEqual(dec["classification"], "cross_build_coexist")
            self.assertEqual(dec["sub_reason"], "different_build_id")
            self.assertEqual(dec["obs_build_id"], BUILD_ID_B_HEX)
            self.assertFalse(dec["is_soundness_contradiction"])
            self.assertFalse(dec["quarantine_triggered"])
            self.assertTrue(dec["coexist_by_generation"])

            # Proof & consumers stay active; BOTH generations coexist side-by-side!
            fmap = self.fact_map(doc)
            self.assertEqual(fmap["fact:orders::reserve_slot"]["status"], "active")
            self.assertEqual(fmap["fact:orders::commit_batch"]["status"], "active")
            roles = {(e["role"], e["build_id"], e["build_generation"]) for e in doc["generation_entries"]}
            self.assertIn(("proof", BUILD_ID_A_HEX, "gen-1"), roles)
            self.assertIn(("obs_observation", BUILD_ID_B_HEX, "gen-2"), roles)
            # Cross-build witness is still preserved verbatim!
            self.assertEqual(len(doc["preserved_witnesses"]), 1)

            # 4b: Same build_id but different build_generation -> also coexists!
            obs_gen2 = self.write_json(
                td,
                "obs_diff_gen.json",
                make_obs(
                    observation_id="obs-diff-gen",
                    fact_id="fact:orders::reserve_slot",
                    build_id=BUILD_ID_A_HEX,
                    build_generation="gen-old-0",
                    violation_observed=True,
                ),
            )
            res_gen = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(obs_gen2), "--json"])
            self.assertEqual(res_gen.returncode, 0, res_gen.stderr)
            d_gen = json.loads(res_gen.stdout)
            self.assertEqual(d_gen["decisions"][0]["classification"], "cross_build_coexist")
            self.assertEqual(d_gen["decisions"][0]["sub_reason"], "different_build_generation")
            self.assertEqual(d_gen["summary"]["quarantined_total"], 0)

    # ── 5. Scenario (c1): Spec / Business Goal Change (R23) ───────────────────

    def test_05_spec_version_drift_blocks_auto_inherit_without_false_contradiction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            obs_spec = self.write_json(
                td,
                "obs_spec_drift.json",
                make_obs(
                    observation_id="obs-new-biz-goal",
                    fact_id="fact:orders::reserve_slot",
                    build_id=BUILD_ID_A_HEX,
                    spec_version="spec-v2",
                    business_goal_changed=True,
                    violation_observed=True,
                ),
            )
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(obs_spec), "--json"])
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            doc = json.loads(res.stdout)
            self.assertEqual(doc["verdict"], "NON_APPLICABLE")
            self.assertFalse(doc["proved"])  # New spec MUST NEVER appear proved!
            self.assertEqual(doc["summary"]["quarantined_total"], 0)

            dec = doc["decisions"][0]
            self.assertEqual(dec["classification"], "spec_version_drift")
            self.assertEqual(dec["conflict_bucket"], "version_or_spec_drift")
            self.assertEqual(dec["sub_reason"], "business_goal_changed")
            self.assertFalse(dec["is_soundness_contradiction"])
            self.assertFalse(dec["quarantine_triggered"])
            self.assertTrue(dec["auto_inherit_blocked"])
            self.assertFalse(dec["new_spec_inherits_proof"])

            # Old proof retained strictly for spec-v1, NOT falsely quarantined
            fmap = self.fact_map(doc)
            f = fmap["fact:orders::reserve_slot"]
            self.assertEqual(f["status"], "active")
            self.assertEqual(f["spec_version"], "spec-v1")
            self.assertIn("spec_version=spec-v2", f["non_applicable_scopes"])

            # Explicit spec inheritance block prevents new spec from auto-inheriting PROVED
            self.assertEqual(len(doc["spec_inheritance_blocks"]), 1)
            blk = doc["spec_inheritance_blocks"][0]
            self.assertEqual(blk["proved_spec_version"], "spec-v1")
            self.assertEqual(blk["new_spec_version"], "spec-v2")
            self.assertFalse(blk["auto_inherit_allowed"])
            self.assertEqual(blk["status"], "unverified_requires_reverify")

    # ── 6. Scenario (c2): Rule-vs-Impl Version Mismatch (R22) & Model Drift ──

    def test_06_rule_vs_impl_version_mismatch_and_model_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            batch = {
                "schema": "kova.obs.verify.observation.v1",
                "observations": [
                    make_obs(
                        observation_id="obs-rule-v2",
                        fact_id="fact:orders::reserve_slot",
                        rule_version="rule-v2",
                        impl_version="impl-v1",
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-rule-v2"),
                    ),
                    make_obs(
                        observation_id="obs-impl-v2",
                        fact_id="fact:billing::calc_tax",
                        rule_version="rule-v1",
                        impl_version="impl-v2",
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-impl-v2"),
                    ),
                    make_obs(
                        observation_id="obs-model-v2",
                        fact_id="fact:billing::emit_invoice",
                        model_version="model-v2-math-int",
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-model-v2"),
                    ),
                ],
            }
            op = self.write_json(td, "obs_versions.json", batch)
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(op), "--json"])
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["verdict"], "NON_APPLICABLE")
            self.assertFalse(doc["proved"])
            self.assertEqual(doc["summary"]["quarantined_total"], 0)
            self.assertEqual(doc["summary"]["version_drift"], 3)

            decs = {d["observation_id"]: d for d in doc["decisions"]}
            self.assertEqual(decs["obs-rule-v2"]["classification"], "rule_impl_version_mismatch")
            self.assertEqual(decs["obs-rule-v2"]["sub_reason"], "rule_version_mismatch")
            self.assertTrue(decs["obs-rule-v2"]["coexist_by_generation"])
            self.assertTrue(decs["obs-rule-v2"]["auto_inherit_blocked"])
            self.assertFalse(decs["obs-rule-v2"]["is_soundness_contradiction"])

            self.assertEqual(decs["obs-impl-v2"]["classification"], "rule_impl_version_mismatch")
            self.assertEqual(decs["obs-impl-v2"]["sub_reason"], "impl_version_mismatch")
            self.assertTrue(decs["obs-impl-v2"]["coexist_by_generation"])
            self.assertTrue(decs["obs-impl-v2"]["auto_inherit_blocked"])

            self.assertEqual(decs["obs-model-v2"]["classification"], "model_mismatch")
            self.assertEqual(decs["obs-model-v2"]["sub_reason"], "model_version_mismatch")
            self.assertTrue(decs["obs-model-v2"]["auto_inherit_blocked"])

            self.assertEqual(len(doc["spec_inheritance_blocks"]), 3)
            self.assertTrue(all(not b["auto_inherit_allowed"] for b in doc["spec_inheritance_blocks"]))

    # ── 7. Scenario (d1): Premise Not Satisfied vs True Conflict (R23) ────────

    def test_07_premise_not_satisfied_vs_premised_true_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # 7a: Unsatisfied premise & outside input domain -> NOT a proof contradiction!
            batch_excl = {
                "schema": "kova.obs.verify.observation.v1",
                "observations": [
                    make_obs(
                        observation_id="obs-bad-premise",
                        fact_id="fact:orders::reserve_slot",
                        premise_status="violated",
                        unsatisfied_premises=["qty > 0"],
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-bad-premise"),
                    ),
                    make_obs(
                        observation_id="obs-out-of-domain",
                        fact_id="fact:billing::calc_tax",
                        input_domain="cents == -99",
                        in_proof_domain=False,
                        premise_status="satisfied",
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-ood"),
                    ),
                    make_obs(
                        observation_id="obs-trusted-premise-unmet",
                        fact_id="fact:orders::premised_slab",
                        premise_status="violated",
                        unsatisfied_premises=["slab_base_aligned"],
                        violation_observed=True,
                        witness=make_witness(witness_id="wit-tp-unmet"),
                    ),
                ],
            }
            op = self.write_json(td, "obs_premises.json", batch_excl)
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(op), "--json"])
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["summary"]["quarantined_total"], 0)
            self.assertEqual(doc["summary"]["premise_not_satisfied"], 3)
            for d in doc["decisions"]:
                self.assertEqual(d["classification"], "premise_not_satisfied")
                self.assertFalse(d["is_soundness_contradiction"])
                self.assertFalse(d["quarantine_triggered"])
                self.assertTrue(d["out_of_scope_for_site"])

            # 7b: Contrast — SAME `PREMISED` fact WITH premises satisfied + complete probe -> TRUE CONFLICT!
            op_true = self.write_json(
                td,
                "obs_premised_true_conflict.json",
                make_obs(
                    observation_id="obs-tp-satisfied-but-violated",
                    fact_id="fact:orders::premised_slab",
                    input_domain="slab_base_aligned && slot < cap",
                    premise_status="satisfied",
                    violation_observed=True,
                    witness=make_witness(witness_id="wit-tp-conflict"),
                ),
            )
            res_true = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(op_true), "--json"])
            self.assertEqual(res_true.returncode, 12, res_true.stderr)
            d_true = json.loads(res_true.stdout)
            dec = d_true["decisions"][0]
            self.assertEqual(dec["classification"], "same_build_contradiction")
            self.assertEqual(dec["sub_reason"], "same_build_premised_proof_contradiction")
            self.assertEqual(dec["proof_verdict"], "PREMISED")
            self.assertEqual(dec["proof_evidence_kind"], "conditional")
            self.assertTrue(dec["quarantine_triggered"])

    # ── 8. Scenario (d2): Probe Gap / Dropped Events / KOBS Degraded ──────────

    def test_08_probe_gaps_and_kobs_degraded_never_trigger_false_quarantine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            kobs_dropped = td / "dropped.kobs"
            kobs_dropped.write_bytes(make_kobs_v2(build_id=BUILD_ID_A_BYTES, dropped_events=5))

            kobs_wrapped = td / "wrapped.kobs"
            kobs_wrapped.write_bytes(make_kobs_v2(build_id=BUILD_ID_A_BYTES, slot_count=8, next_seq=14, dropped_events=0))

            kobs_drift = td / "drift.kobs"
            kobs_drift.write_bytes(make_kobs_v2(build_id=BUILD_ID_A_BYTES, flags=17))  # bit 4 = CLOCK_DRIFT

            kobs_mismatch = td / "mismatch_b.kobs"
            kobs_mismatch.write_bytes(make_kobs_v2(build_id=BUILD_ID_B_BYTES))

            kobs_corrupt = td / "corrupt.kobs"
            kobs_corrupt.write_bytes(b"NOT_KOBS")

            batch = {
                "schema": "kova.obs.verify.observation.v1",
                "observations": [
                    make_obs(observation_id="gap-kobs-dropped", kobs_path=str(kobs_dropped)),
                    make_obs(observation_id="gap-kobs-wrapped", kobs_path=str(kobs_wrapped)),
                    make_obs(observation_id="gap-kobs-drift", kobs_path=str(kobs_drift)),
                    make_obs(observation_id="gap-kobs-mismatch", build_id=BUILD_ID_A_HEX, kobs_path=str(kobs_mismatch)),
                    make_obs(observation_id="gap-kobs-corrupt", kobs_path=str(kobs_corrupt)),
                    make_obs(observation_id="gap-missing-build-id", build_id=""),
                    make_obs(observation_id="gap-missing-probe-site", missing_probe_sites=["orders::reserve_slot:L42"]),
                    make_obs(observation_id="gap-missing-wakeup", missing_wakeup=True),
                    make_obs(observation_id="gap-premise-unknown", premise_status="unknown"),
                ],
            }
            op = self.write_json(td, "obs_gaps.json", batch)
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(op), "--json"])
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["summary"]["quarantined_total"], 0)
            self.assertEqual(doc["summary"]["probe_gap"], 9)

            decs = {d["observation_id"]: d for d in doc["decisions"]}
            expected_reasons = {
                "gap-kobs-dropped": "dropped_events",
                "gap-kobs-wrapped": "ring_wrap_loss",
                "gap-kobs-drift": "clock_drift_degraded",
                "gap-kobs-mismatch": "kobs_build_id_mismatch",
                "gap-kobs-corrupt": "invalid_kobs_capture",
                "gap-missing-build-id": "missing_build_identity",
                "gap-missing-probe-site": "missing_probe_sites",
                "gap-missing-wakeup": "missing_wakeup",
                "gap-premise-unknown": "premise_unobserved",
            }
            for oid, reason in expected_reasons.items():
                self.assertEqual(decs[oid]["classification"], "probe_gap", oid)
                self.assertEqual(decs[oid]["sub_reason"], reason, oid)
                self.assertFalse(decs[oid]["is_soundness_contradiction"], oid)
                self.assertFalse(decs[oid]["quarantine_triggered"], oid)
                self.assertTrue(decs[oid]["probe_degraded"], oid)

    # ── 9. KOV-1903 Raw Evidence Mapping Preservation ─────────────────────────

    def test_09_kov1903_raw_non_proved_evidence_never_upgraded_or_falsely_contradicted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cases = [
                ("obs-zero", "fact:orders::zero_target_helper", "zero-target"),
                ("obs-vacuous", "fact:orders::vacuous_loop", "vacuous"),
                ("obs-unreach", "fact:orders::unreachable_branch", "unreachable"),
                ("obs-contra", "fact:orders::contradictory_pre", "contradictory-premises"),
                ("obs-timeout", "fact:orders::timeout_goal", "timeout"),
            ]
            batch = {
                "schema": "kova.obs.verify.observation.v1",
                "observations": [
                    make_obs(
                        observation_id=oid,
                        fact_id=fid,
                        input_domain="",
                        violation_observed=True,
                        witness=make_witness(witness_id=f"wit-{oid}"),
                    )
                    for oid, fid, _ in cases
                ],
            }
            op = self.write_json(td, "obs_kov1903.json", batch)
            res = self.run_kova(["verify", "reconcile", "--ledger", str(BASE_LEDGER_PATH), "--obs", str(op), "--json"])
            self.assertEqual(res.returncode, 0, res.stderr)
            doc = json.loads(res.stdout)
            self.assertFalse(doc["proved"])
            self.assertEqual(doc["summary"]["non_proved_claim"], 5)
            self.assertEqual(doc["summary"]["quarantined_total"], 0)
            decs = {d["observation_id"]: d for d in doc["decisions"]}
            fmap = self.fact_map(doc)
            for oid, fid, expected_ev in cases:
                self.assertEqual(decs[oid]["classification"], "non_proved_claim", oid)
                self.assertEqual(decs[oid]["sub_reason"], expected_ev, oid)
                self.assertEqual(decs[oid]["proof_evidence_kind"], expected_ev, oid)
                self.assertFalse(decs[oid]["is_soundness_contradiction"], oid)
                self.assertFalse(fmap[fid]["strong_guarantee_allowed"], fid)
                self.assertEqual(fmap[fid]["verify_evidence_kind"], expected_ev, fid)

    # ── 10. Quarantine Recovery Gate: Rejections vs Fresh Post-Fix Recovery ───

    def test_10_quarantine_recovery_gate_rejects_stale_same_build_and_restores_on_fresh_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            witness_obj = make_witness(witness_id="wit-keep-forever", build_id=BUILD_ID_A_HEX)
            obs_path = self.write_json(td, "obs.json", make_obs(witness=witness_obj))
            q_ledger = td / "quarantined.json"

            # Step 1: Trigger same-build quarantine
            r1 = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(BASE_LEDGER_PATH),
                "--obs", str(obs_path),
                "--out-ledger", str(q_ledger),
                "--json",
            ])
            self.assertEqual(r1.returncode, 12, r1.stderr)
            q_doc = json.loads(r1.stdout)
            orig_sha = q_doc["preserved_witnesses"][0]["raw_witness_sha256"]

            # Step 2: Exhaustive negative recovery rejections (EVERY ONE must fail closed with exit 12!)
            tampered_vr = compute_receipt_integrity(salt="tampered-ok")
            tampered_vr["receipt_digest"] = "0" * 64

            # Also seed a ledger copy whose quarantined fact carries a real valid SHA-256 receipt
            # so replay testing exercises full cryptographic verification before hitting replay detection.
            orig_vr = compute_receipt_integrity(
                target_functions=["orders::reserve_slot"],
                salt="orig-quarantined-build-a",
            )
            replayed_q_data = json.loads(q_ledger.read_text(encoding="utf-8"))
            for item in replayed_q_data["facts"]:
                if item["fact_id"] == "fact:orders::reserve_slot":
                    item["receipt_digest"] = orig_vr["receipt_digest"]
                    item["invalidation_digest"] = orig_vr["invalidation"]["invalidation_digest"]
            replayed_q_ledger = self.write_json(td, "quarantined_real_digest.json", replayed_q_data)
            replayed_rec = self.write_json(
                td,
                "rec_replayed_full.json",
                make_recovery(
                    receipt_id="r-replayed-full",
                    build_id=BUILD_ID_B_HEX,
                    target_fact_ids=["fact:orders::reserve_slot"],
                    verify_receipt=orig_vr,
                ),
            )
            r_rep = self.run_kova(["verify", "reconcile", "--ledger", str(replayed_q_ledger), "--recover", str(replayed_rec), "--json"])
            self.assertEqual(r_rep.returncode, 12, r_rep.stderr)
            rep_doc = json.loads(r_rep.stdout)
            self.assertEqual(rep_doc["verdict"], "RECOVERY_REJECTED")
            self.assertIn("rejected_stale_receipt", [x["outcome"] for x in rep_doc["recoveries"]])

            negative_cases = [
                (
                    "same_build",
                    make_recovery(receipt_id="r-same-build", build_id=BUILD_ID_A_HEX, salt="same-build"),
                    "rejected_same_build",
                ),
                (
                    "stale_flag",
                    make_recovery(
                        receipt_id="r-stale-flag",
                        build_id=BUILD_ID_B_HEX,
                        receipt_fresh=False,
                        stale_reasons=["source_digest changed"],
                        salt="stale-1",
                    ),
                    "rejected_stale_receipt",
                ),
                (
                    "stale_verdict",
                    make_recovery(
                        receipt_id="r-stale-verdict",
                        build_id=BUILD_ID_B_HEX,
                        verify_receipt=compute_receipt_integrity(verdict="STALE", status="stale", exit_code=11, salt="stale-2"),
                    ),
                    "rejected_stale_receipt",
                ),
                (
                    "incomplete_receipt_stub_no_summary_or_inv",
                    {
                        "schema": "kova.verify.recovery.v1",
                        "receipt_id": "r-stub-no-proof",
                        "build_id": BUILD_ID_B_HEX,
                        "verdict": "PROVED",
                        "status": "proved",
                        "receipt_digest": "9" * 64,
                        "target_fact_ids": ["fact:orders::reserve_slot"],
                    },
                    "rejected_incomplete_receipt",
                ),
                (
                    "incomplete_receipt_summary_without_invalidation",
                    {
                        "schema": "kova.verify.recovery.v1",
                        "receipt_id": "r-stub-summary-only",
                        "build_id": BUILD_ID_B_HEX,
                        "verdict": "PROVED",
                        "status": "proved",
                        "receipt_digest": "9" * 64,
                        "summary": {"functions": 1, "goals_total": 2, "goals_proved": 2, "goals_failed": 0},
                        "target_fact_ids": ["fact:orders::reserve_slot"],
                    },
                    "rejected_incomplete_receipt",
                ),
                (
                    "tampered_digest",
                    make_recovery(receipt_id="r-tampered", build_id=BUILD_ID_B_HEX, verify_receipt=tampered_vr),
                    "rejected_tampered_digest",
                ),
                (
                    "missing_build_id",
                    make_recovery(receipt_id="r-no-build", build_id="", salt="nobuild"),
                    "rejected_missing_build_id",
                ),
                (
                    "missing_receipt_digest",
                    {
                        "schema": "kova.verify.recovery.v1",
                        "receipt_id": "r-no-digest",
                        "build_id": BUILD_ID_B_HEX,
                        "verdict": "PROVED",
                        "status": "proved",
                        "target_fact_ids": ["fact:orders::reserve_slot"],
                    },
                    "rejected_missing_receipt_digest",
                ),
                (
                    "non_proved_no_goals",
                    make_recovery(
                        receipt_id="r-no-goals",
                        build_id=BUILD_ID_B_HEX,
                        verify_receipt=compute_receipt_integrity(
                            verdict="NO_GOALS", status="no_goals", exit_code=0, goals_total=0, goals_proved=0, salt="ng",
                        ),
                    ),
                    "rejected_non_proved_verdict",
                ),
                (
                    "non_proved_premised_for_mode_a",
                    make_recovery(
                        receipt_id="r-premised",
                        build_id=BUILD_ID_B_HEX,
                        verify_receipt=compute_receipt_integrity(
                            verdict="PREMISED", status="premised", exit_code=0, trusted_premise_count=1, salt="prem",
                        ),
                    ),
                    "rejected_non_proved_verdict",
                ),
                (
                    "spec_mismatch",
                    make_recovery(receipt_id="r-spec-v2", build_id=BUILD_ID_B_HEX, spec_version="spec-v2", salt="specv2"),
                    "rejected_spec_mismatch",
                ),
                (
                    "model_id_mismatch",
                    make_recovery(
                        receipt_id="r-model-id-mismatch",
                        build_id=BUILD_ID_B_HEX,
                        model_id="different-model-id",
                        model_version="model-v1",
                        salt="modelid",
                    ),
                    "rejected_spec_mismatch",
                ),
                (
                    "unrelated_scope",
                    make_recovery(
                        receipt_id="r-unrelated",
                        build_id=BUILD_ID_B_HEX,
                        target_fact_ids=["fact:nonexistent"],
                        salt="unrel",
                    ),
                    "rejected_scope_mismatch",
                ),
                (
                    "scope_smuggling_target_functions_mismatch",
                    make_recovery(
                        receipt_id="r-scope-smuggle",
                        build_id=BUILD_ID_B_HEX,
                        target_fact_ids=["fact:orders::reserve_slot"],
                        target_functions=["billing::calc_tax"],
                        salt="smuggle-scope",
                    ),
                    "rejected_scope_mismatch",
                ),
                (
                    "scope_smuggling_empty_target_functions",
                    make_recovery(
                        receipt_id="r-empty-scope-fns",
                        build_id=BUILD_ID_B_HEX,
                        target_fact_ids=["fact:orders::reserve_slot"],
                        target_functions=[],
                        salt="empty-scope",
                    ),
                    "rejected_scope_mismatch",
                ),
                (
                    "consumer_before_upstream_root",
                    make_recovery(
                        receipt_id="r-consumer-only",
                        build_id=BUILD_ID_B_HEX,
                        target_fact_ids=["fact:orders::commit_batch"],
                        target_functions=["orders::commit_batch"],
                        salt="consonly",
                    ),
                    "rejected_upstream_quarantined",
                ),
            ]

            # Also verify a clean OBS observation (violation_observed=False) NEVER clears an active quarantine!
            clean_obs_path = self.write_json(
                td,
                "obs_clean_same_build.json",
                make_obs(observation_id="obs-clean-no-clear", violation_observed=False),
            )
            r_clean_no_clear = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(q_ledger),
                "--obs", str(clean_obs_path),
                "--json",
            ])
            self.assertEqual(r_clean_no_clear.returncode, 12, r_clean_no_clear.stderr)
            c_doc = json.loads(r_clean_no_clear.stdout)
            self.assertEqual(c_doc["verdict"], "QUARANTINED")
            self.assertEqual(c_doc["summary"]["quarantined_total"], 4)
            self.assertEqual(c_doc["decisions"][0]["classification"], "consistent")

            for name, rec_payload, expected_outcome in negative_cases:
                rp = self.write_json(td, f"rec_{name}.json", rec_payload)
                rr = self.run_kova(["verify", "reconcile", "--ledger", str(q_ledger), "--recover", str(rp), "--json"])
                self.assertEqual(rr.returncode, 12, f"case={name}\nstdout={rr.stdout}\nstderr={rr.stderr}")
                rdoc = json.loads(rr.stdout)
                self.assertEqual(rdoc["verdict"], "RECOVERY_REJECTED", name)
                self.assertEqual(rdoc["summary"]["recovery_accepted"], 0, name)
                self.assertGreaterEqual(rdoc["summary"]["recovery_rejected"], 1, name)
                self.assertEqual(rdoc["summary"]["quarantined_total"], 4, name)
                outcomes = [x["outcome"] for x in rdoc["recoveries"]]
                self.assertIn(expected_outcome, outcomes, f"case={name}, outcomes={outcomes}")

            # Step 3: Partial recovery (target_fact_ids narrows broader verified receipt scope to ONLY upstream root!) ->
            # root recovers, consumers stay quarantined awaiting their own fresh post-fix receipt!
            rec_root_only = self.write_json(
                td,
                "rec_root_only.json",
                make_recovery(
                    receipt_id="r-root-only-b",
                    build_id=BUILD_ID_B_HEX,
                    target_fact_ids=["fact:orders::reserve_slot"],
                    target_functions=["orders::reserve_slot", "orders::commit_batch"],
                    salt="root-only-b",
                ),
            )
            partial_ledger = td / "partial_recovered.json"
            r_part = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(q_ledger),
                "--recover", str(rec_root_only),
                "--out-ledger", str(partial_ledger),
                "--json",
            ])
            self.assertEqual(r_part.returncode, 12, r_part.stderr)
            pdoc = json.loads(r_part.stdout)
            pfmap = self.fact_map(pdoc)
            self.assertEqual(pfmap["fact:orders::reserve_slot"]["status"], "active")
            self.assertEqual(pfmap["fact:orders::reserve_slot"]["build_id"], BUILD_ID_B_HEX)
            self.assertEqual(pfmap["fact:orders::reserve_slot"]["recovery_count"], 1)
            self.assertEqual(pfmap["fact:orders::commit_batch"]["status"], "quarantined_transitive")
            self.assertEqual(pfmap["fact:orders::settle_ledger"]["status"], "quarantined_transitive")

            # Step 4: Full fresh post-fix recovery on BUILD_ID_B covering root + all transitive consumers!
            rec_full = self.write_json(
                td,
                "rec_full_b.json",
                make_recovery(
                    receipt_id="r-full-postfix-b",
                    build_id=BUILD_ID_B_HEX,
                    build_generation="gen-2",
                    target_functions=[
                        "orders::reserve_slot",
                        "orders::commit_batch",
                        "orders::settle_ledger",
                        "orders::diamond_audit",
                    ],
                    salt="full-postfix-b",
                ),
            )
            recovered_ledger = td / "recovered_ledger.json"
            r_ok = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(q_ledger),
                "--recover", str(rec_full),
                "--out-ledger", str(recovered_ledger),
                "--json",
            ])
            self.assertEqual(r_ok.returncode, 0, f"stdout={r_ok.stdout}\nstderr={r_ok.stderr}")
            ok_doc = json.loads(r_ok.stdout)
            self.assertEqual(ok_doc["verdict"], "RECOVERED")
            self.assertEqual(ok_doc["summary"]["quarantined_total"], 0)
            self.assertEqual(ok_doc["summary"]["recovery_accepted"], 4)
            self.assertEqual(ok_doc["summary"]["recovery_rejected"], 0)

            rfmap = self.fact_map(ok_doc)
            for fid in (
                "fact:orders::reserve_slot",
                "fact:orders::commit_batch",
                "fact:orders::settle_ledger",
                "fact:orders::diamond_audit",
            ):
                self.assertEqual(rfmap[fid]["status"], "active", fid)
                self.assertTrue(rfmap[fid]["strong_guarantee_allowed"], fid)
                self.assertEqual(rfmap[fid]["build_id"], BUILD_ID_B_HEX, fid)
                self.assertEqual(rfmap[fid]["build_generation"], "gen-2", fid)
                self.assertEqual(rfmap[fid]["rollback_required_optimizations"], [], fid)

            # CRITICAL RFC 0053 INVARIANT: original OBS witness MUST STILL be preserved verbatim after recovery!
            self.assertEqual(len(ok_doc["preserved_witnesses"]), 1)
            self.assertEqual(ok_doc["preserved_witnesses"][0]["raw_witness"], witness_obj)
            self.assertEqual(ok_doc["preserved_witnesses"][0]["raw_witness_sha256"], orig_sha)
            self.assertIn("wit-keep-forever", rfmap["fact:orders::reserve_slot"]["quarantine_witness_ids"])

    # ── 11. Full Non-Mocked E2E: Real Z3 `kova verify` + Real KOBS + Reconcile ─

    def test_11_real_z3_verify_receipt_facts_kobs_quarantine_and_postfix_recovery_e2e(self) -> None:
        if not self.z3:
            self.skipTest("z3 unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            src = td / "ledger_kernel.kova"
            src.write_text(
                "package ledger_kernel\n\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res >= 0 && res <= 100)\n"
                "pub fn safe_clamp(x: i64) -> i64 {\n"
                "    return x\n"
                "}\n\n"
                "@requires(y >= 0 && y <= 1000)\n"
                "@ensures(res => res == y + y)\n"
                "pub fn safe_double(y: i64) -> i64 {\n"
                "    return y + y\n"
                "}\n",
                encoding="utf-8",
            )
            r1_path = td / "r1.json"
            f1_path = td / "f1.json"
            v1 = self.run_kova([
                "verify", "--solver", self.z3,
                "--emit-receipt", str(r1_path),
                "--emit-facts", str(f1_path),
                "--json", str(src),
            ])
            self.assertEqual(v1.returncode, 0, f"stdout={v1.stdout}\nstderr={v1.stderr}")
            v1_doc = json.loads(v1.stdout)
            self.assertEqual(v1_doc["verdict"], "PROVED")

            # Real KOBS v2 binary for build A
            kobs_a = td / "build_a.kobs"
            kobs_a.write_bytes(make_kobs_v2(build_id=BUILD_ID_A_BYTES, dropped_events=0))

            obs_violation = self.write_json(
                td,
                "obs_clamp_violation.json",
                make_obs(
                    observation_id="obs-real-clamp-1",
                    fact_id="fn:safe_clamp",
                    build_id=BUILD_ID_A_HEX,
                    build_generation="gen-1",
                    spec_version="spec-v1",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    platform="",
                    input_domain="",
                    violation_observed=True,
                    witness=make_witness(
                        witness_id="wit-real-clamp-1",
                        build_id=BUILD_ID_A_HEX,
                        bundle="build_a.kobs",
                        fn="safe_clamp",
                    ),
                ),
            )
            ledger_q = td / "real_quarantined_ledger.json"
            eff_q = td / "real_effective_facts.json"

            rec_q = self.run_kova([
                "verify", "reconcile",
                "--receipt", str(r1_path),
                "--facts", str(f1_path),
                "--build-id", BUILD_ID_A_HEX,
                "--build-generation", "gen-1",
                "--spec-version", "spec-v1",
                "--obs", str(obs_violation),
                "--kobs", str(kobs_a),
                "--out-ledger", str(ledger_q),
                "--emit-effective-facts", str(eff_q),
                "--json",
            ])
            self.assertEqual(rec_q.returncode, 12, f"stdout={rec_q.stdout}\nstderr={rec_q.stderr}")
            q_doc = json.loads(rec_q.stdout)
            self.assertEqual(q_doc["verdict"], "QUARANTINED")
            qfmap = self.fact_map(q_doc)
            self.assertEqual(qfmap["fn:safe_clamp"]["status"], "quarantined_direct")
            self.assertEqual(qfmap["fn:safe_double"]["status"], "active")

            # Trying to recover with the OLD real receipt r1.json on same build_id -> REJECTED!
            bad_rec = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(ledger_q),
                "--recover", str(r1_path),
                "--recovery-build-id", BUILD_ID_A_HEX,
                "--json",
            ])
            self.assertEqual(bad_rec.returncode, 12, bad_rec.stderr)
            self.assertEqual(json.loads(bad_rec.stdout)["verdict"], "RECOVERY_REJECTED")

            # Trying to recover with the OLD real receipt r1.json even with a spoofed new build_id ->
            # STILL REJECTED because receipt_digest / invalidation_digest is identical (replayed)!
            replay_rec = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(ledger_q),
                "--recover", str(r1_path),
                "--recovery-build-id", BUILD_ID_B_HEX,
                "--json",
            ])
            self.assertEqual(replay_rec.returncode, 12, replay_rec.stderr)
            self.assertEqual(json.loads(replay_rec.stdout)["verdict"], "RECOVERY_REJECTED")

            # Now apply a real post-fix edit to safe_clamp and re-run REAL `kova verify --solver z3`!
            src.write_text(
                "package ledger_kernel\n\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res >= 0 && res <= 100)\n"
                "pub fn safe_clamp(x: i64) -> i64 {\n"
                "    if x > 100 { return 100 }\n"
                "    if x < 0 { return 0 }\n"
                "    return x\n"
                "}\n\n"
                "@requires(y >= 0 && y <= 1000)\n"
                "@ensures(res => res == y + y)\n"
                "pub fn safe_double(y: i64) -> i64 {\n"
                "    return y + y\n"
                "}\n",
                encoding="utf-8",
            )
            r2_path = td / "r2.json"
            f2_path = td / "f2.json"
            v2 = self.run_kova([
                "verify", "--solver", self.z3,
                "--emit-receipt", str(r2_path),
                "--emit-facts", str(f2_path),
                "--json", str(src),
            ])
            self.assertEqual(v2.returncode, 0, f"stdout={v2.stdout}\nstderr={v2.stderr}")
            self.assertEqual(json.loads(v2.stdout)["verdict"], "PROVED")

            # Feed the brand-new real Z3 receipt r2.json with BUILD_ID_B -> RECOVERED!
            good_rec = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(ledger_q),
                "--recover", str(r2_path),
                "--recovery-build-id", BUILD_ID_B_HEX,
                "--recovery-spec-version", "spec-v1",
                "--json",
            ])
            self.assertEqual(good_rec.returncode, 0, f"stdout={good_rec.stdout}\nstderr={good_rec.stderr}")
            g_doc = json.loads(good_rec.stdout)
            self.assertEqual(g_doc["verdict"], "RECOVERED")
            self.assertEqual(g_doc["summary"]["quarantined_total"], 0)
            gfmap = self.fact_map(g_doc)
            self.assertEqual(gfmap["fn:safe_clamp"]["status"], "active")
            self.assertEqual(gfmap["fn:safe_clamp"]["build_id"], BUILD_ID_B_HEX)
            # Original witness from build_a.kobs is STILL preserved verbatim!
            self.assertEqual(len(g_doc["preserved_witnesses"]), 1)
            self.assertEqual(g_doc["preserved_witnesses"][0]["witness_id"], "wit-real-clamp-1")

    # ── 12. R1 Hardening: Non-Active/Unresolved Upstreams & Atomic Cycle (SCC) Recovery ─

    def test_12_upstream_inactive_unresolved_and_atomic_cycle_scc_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)

            # 12a: Consumer depending on an upstream in `unverified_spec_drift` OR missing/unresolved `dep_id`
            # MUST NOT reactivate even with a valid complete post-fix receipt!
            drift_and_missing_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "up_drift",
                        "function": "fn_up_drift",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard"],
                        "status": "unverified_spec_drift",
                    },
                    {
                        "fact_id": "cons_drift",
                        "function": "fn_cons_drift",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["up_drift"],
                        "runtime_protections": ["guard"],
                        "status": "quarantined_transitive",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                    },
                    {
                        "fact_id": "cons_missing_dep",
                        "function": "fn_cons_missing",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["fact:nonexistent_upstream"],
                        "runtime_protections": ["guard"],
                        "status": "quarantined_transitive",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                    },
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_bad = self.write_json(td, "bad_upstreams_ledger.json", drift_and_missing_ledger)
            rec_bad = self.write_json(
                td,
                "rec_bad_upstreams.json",
                make_recovery(
                    receipt_id="r-bad-upstreams",
                    build_id=BUILD_ID_B_HEX,
                    spec_version="",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    target_fact_ids=["cons_drift", "cons_missing_dep"],
                    target_functions=["fn_cons_drift", "fn_cons_missing"],
                    salt="bad-upstreams",
                ),
            )
            r_bad = self.run_kova(["verify", "reconcile", "--ledger", str(lp_bad), "--recover", str(rec_bad), "--json"])
            self.assertEqual(r_bad.returncode, 12, f"stdout={r_bad.stdout}\nstderr={r_bad.stderr}")
            bdoc = json.loads(r_bad.stdout)
            self.assertEqual(bdoc["verdict"], "RECOVERY_REJECTED")
            self.assertEqual(bdoc["summary"]["recovery_accepted"], 0)
            outcomes_by_fact = {r["fact_id"]: r["outcome"] for r in bdoc["recoveries"]}
            self.assertEqual(outcomes_by_fact["cons_drift"], "rejected_upstream_inactive")
            self.assertEqual(outcomes_by_fact["cons_missing_dep"], "rejected_upstream_unresolved")
            bfmap = self.fact_map(bdoc)
            self.assertEqual(bfmap["cons_drift"]["status"], "quarantined_transitive")
            self.assertEqual(bfmap["cons_missing_dep"]["status"], "quarantined_transitive")

            # 12b: Jointly verified dependency cycle (A <-> B) with active external dep E:
            #   - Partial recovery targeting ONLY A -> REJECTED (both stay quarantined)
            #   - Atomic recovery targeting BOTH {A, B} -> BOTH recover cleanly (exit 0, RECOVERED, witness retained!)
            scc_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "E_active",
                        "function": "fn_ext",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard_e"],
                        "status": "active",
                    },
                    {
                        "fact_id": "A_cyc",
                        "function": "fn_a_cyc",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["B_cyc", "E_active"],
                        "runtime_protections": ["guard_a"],
                        "status": "active",
                    },
                    {
                        "fact_id": "B_cyc",
                        "function": "fn_b_cyc",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["A_cyc"],
                        "runtime_protections": ["guard_b"],
                        "pco_facts": [{"kind": "no_overflow", "expr": "y >= 0"}],
                        "status": "active",
                    },
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_scc = self.write_json(td, "scc_ledger.json", scc_ledger)
            obs_scc = self.write_json(
                td,
                "obs_scc.json",
                make_obs(
                    observation_id="obs-scc-a",
                    fact_id="A_cyc",
                    build_id=BUILD_ID_A_HEX,
                    spec_version="",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    platform="",
                    input_domain="",
                    violation_observed=True,
                    witness=make_witness(witness_id="wit-scc-a", build_id=BUILD_ID_A_HEX, fn="fn_a_cyc"),
                ),
            )
            scc_q_ledger = td / "scc_quarantined.json"
            r_scc_q = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(lp_scc),
                "--obs", str(obs_scc),
                "--out-ledger", str(scc_q_ledger),
                "--json",
            ])
            self.assertEqual(r_scc_q.returncode, 12, r_scc_q.stderr)
            sq_doc = json.loads(r_scc_q.stdout)
            sq_fmap = self.fact_map(sq_doc)
            self.assertEqual(sq_fmap["A_cyc"]["status"], "quarantined_direct")
            self.assertEqual(sq_fmap["B_cyc"]["status"], "quarantined_transitive")
            self.assertEqual(sq_fmap["E_active"]["status"], "active")

            # Partial cycle recovery (ONLY A_cyc) -> REJECTED because B_cyc is still quarantined!
            rec_scc_partial = self.write_json(
                td,
                "rec_scc_partial.json",
                make_recovery(
                    receipt_id="r-scc-partial",
                    build_id=BUILD_ID_B_HEX,
                    spec_version="",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    target_fact_ids=["A_cyc"],
                    target_functions=["fn_a_cyc"],
                    salt="scc-partial",
                ),
            )
            r_scc_part = self.run_kova(["verify", "reconcile", "--ledger", str(scc_q_ledger), "--recover", str(rec_scc_partial), "--json"])
            self.assertEqual(r_scc_part.returncode, 12, r_scc_part.stderr)
            sp_doc = json.loads(r_scc_part.stdout)
            self.assertEqual(sp_doc["verdict"], "RECOVERY_REJECTED")
            self.assertEqual(sp_doc["summary"]["recovery_accepted"], 0)
            self.assertIn("rejected_upstream_quarantined", [x["outcome"] for x in sp_doc["recoveries"]])

            # Atomic cycle recovery covering BOTH {A_cyc, B_cyc} -> BOTH recover atomically!
            rec_scc_joint = self.write_json(
                td,
                "rec_scc_joint.json",
                make_recovery(
                    receipt_id="r-scc-joint",
                    build_id=BUILD_ID_B_HEX,
                    spec_version="",
                    rule_version="",
                    impl_version="",
                    model_id="",
                    model_version="",
                    target_fact_ids=["A_cyc", "B_cyc"],
                    target_functions=["fn_a_cyc", "fn_b_cyc"],
                    salt="scc-joint",
                ),
            )
            r_scc_ok = self.run_kova(["verify", "reconcile", "--ledger", str(scc_q_ledger), "--recover", str(rec_scc_joint), "--json"])
            self.assertEqual(r_scc_ok.returncode, 0, f"stdout={r_scc_ok.stdout}\nstderr={r_scc_ok.stderr}")
            sok_doc = json.loads(r_scc_ok.stdout)
            self.assertEqual(sok_doc["verdict"], "RECOVERED")
            self.assertEqual(sok_doc["summary"]["recovery_accepted"], 2)
            self.assertEqual(sok_doc["summary"]["quarantined_total"], 0)
            sok_fmap = self.fact_map(sok_doc)
            self.assertEqual(sok_fmap["A_cyc"]["status"], "active")
            self.assertEqual(sok_fmap["B_cyc"]["status"], "active")
            self.assertEqual(len(sok_doc["preserved_witnesses"]), 1)
            self.assertEqual(sok_doc["preserved_witnesses"][0]["witness_id"], "wit-scc-a")

            # 12c: Cycle A <-> B where B ALSO depends on non-active external C (`unverified_spec_drift`):
            # even when a fresh receipt covers BOTH {A, B}, pruning B MUST cascade to prune A!
            scc_blocked_data = json.loads(scc_q_ledger.read_text(encoding="utf-8"))
            scc_blocked_data["facts"].append({
                "fact_id": "C_drifted",
                "function": "fn_c_drifted",
                "verify_verdict": "PROVED",
                "build_id": BUILD_ID_A_HEX,
                "depends_on": [],
                "runtime_protections": ["guard_c"],
                "status": "unverified_spec_drift",
            })
            for item in scc_blocked_data["facts"]:
                if item["fact_id"] == "B_cyc":
                    item["depends_on"].append("C_drifted")
            lp_scc_blocked = self.write_json(td, "scc_blocked_ledger.json", scc_blocked_data)
            r_scc_blk = self.run_kova(["verify", "reconcile", "--ledger", str(lp_scc_blocked), "--recover", str(rec_scc_joint), "--json"])
            self.assertEqual(r_scc_blk.returncode, 12, f"stdout={r_scc_blk.stdout}\nstderr={r_scc_blk.stderr}")
            sblk_doc = json.loads(r_scc_blk.stdout)
            self.assertEqual(sblk_doc["verdict"], "RECOVERY_REJECTED")
            self.assertEqual(sblk_doc["summary"]["recovery_accepted"], 0)
            self.assertEqual(sblk_doc["summary"]["quarantined_total"], 2)
            blk_outcomes = {r["fact_id"]: r["outcome"] for r in sblk_doc["recoveries"]}
            self.assertEqual(blk_outcomes["B_cyc"], "rejected_upstream_inactive")
            self.assertEqual(blk_outcomes["A_cyc"], "rejected_upstream_quarantined")


    # ── 13. v2 Receipt Integrity in Wrapped/Batch Recovery & Anti-Downgrade ──

    def test_13_v2_receipt_wrapped_batch_and_fail_closed_anti_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # Single quarantined fact
            q_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "fact:orders::reserve_slot",
                        "function": "orders::reserve_slot",
                        "verify_verdict": "PROVED",
                        "proof_mode": "exact",
                        "build_id": BUILD_ID_A_HEX,
                        "build_generation": "gen-1",
                        "spec_version": "spec-v1",
                        "rule_version": "rule-v1",
                        "impl_version": "impl-v1",
                        "model_id": "bv64-slot-model",
                        "model_version": "model-v1",
                        "depends_on": [],
                        "runtime_protections": ["guard_slot"],
                        "status": "quarantined_direct",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "same-build violation",
                    }
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp = self.write_json(td, "q_ledger.json", q_ledger)

            # 13a: Valid v2 receipt in wrapped mode (`verify_receipt`) -> recovered
            vr_v2 = compute_receipt_integrity_v2(
                target_functions=["orders::reserve_slot"],
                salt="v2-wrapped",
            )
            wrapped = make_recovery(
                receipt_id="rec-v2-wrapped",
                target_fact_ids=["fact:orders::reserve_slot"],
                verify_receipt=vr_v2,
            )
            rp_wrap = self.write_json(td, "rec_v2_wrapped.json", wrapped)
            r_wrap = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_wrap), "--json"])
            self.assertEqual(r_wrap.returncode, 0, f"stdout={r_wrap.stdout}\nstderr={r_wrap.stderr}")
            w_doc = json.loads(r_wrap.stdout)
            self.assertEqual(len(w_doc["recoveries"]), 1)
            self.assertEqual(w_doc["recoveries"][0]["outcome"], "recovered")
            self.assertTrue(w_doc["recoveries"][0]["accepted"])

            # 13b: Valid v2 receipt in batch mode (`recoveries` array) -> recovered
            vr_v2_batch = compute_receipt_integrity_v2(
                target_functions=["orders::reserve_slot"],
                salt="v2-batch",
            )
            vr_v2_batch["build_id"] = BUILD_ID_B_HEX
            vr_v2_batch["spec_version"] = "spec-v1"
            vr_v2_batch["rule_version"] = "rule-v1"
            vr_v2_batch["impl_version"] = "impl-v1"
            vr_v2_batch["model_id"] = "bv64-slot-model"
            vr_v2_batch["model_version"] = "model-v1"
            batch_doc = {
                "schema": "kova.verify.recovery.v1",
                "recoveries": [vr_v2_batch],
            }
            rp_batch = self.write_json(td, "rec_v2_batch.json", batch_doc)
            r_batch = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_batch), "--json"])
            self.assertEqual(r_batch.returncode, 0, f"stdout={r_batch.stdout}\nstderr={r_batch.stderr}")
            b_doc = json.loads(r_batch.stdout)
            self.assertEqual(len(b_doc["recoveries"]), 1)
            self.assertEqual(b_doc["recoveries"][0]["outcome"], "recovered")
            self.assertTrue(b_doc["recoveries"][0]["accepted"])

            # 13c: Raw v2 receipt tampered in tcb.used_axioms + forged legacy v1 digest -> fail-closed rejected
            tampered_v2 = copy.deepcopy(vr_v2_batch)
            tampered_v2["tcb"]["used_axioms"] = [{"name": "evil_axiom", "kind": "assume", "module": "x", "file": "x.kova", "line": 1, "verified": False}]
            tampered_v2["tcb"]["used_axioms_count"] = 1
            forged_v1 = compute_receipt_integrity(
                target_functions=["orders::reserve_slot"],
                salt="v2-batch",
            )
            tampered_v2["receipt_digest"] = forged_v1["receipt_digest"]
            rp_tamp = self.write_json(td, "rec_v2_tampered_v1_downgrade.json", tampered_v2)
            r_tamp = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_tamp), "--json"])
            self.assertEqual(r_tamp.returncode, 12, f"stdout={r_tamp.stdout}\nstderr={r_tamp.stderr}")
            t_doc = json.loads(r_tamp.stdout)
            self.assertEqual(len(t_doc["recoveries"]), 1)
            self.assertEqual(t_doc["recoveries"][0]["outcome"], "rejected_tampered_digest")
            self.assertFalse(t_doc["recoveries"][0]["accepted"])

            # 13d: Raw v2 receipt with tampered framework_model + forged v1 digest -> fail-closed rejected
            tampered_fw = copy.deepcopy(vr_v2_batch)
            tampered_fw["framework_model"] = {"kind": "tampered"}
            tampered_fw["framework_digest"] = "0" * 64
            tampered_fw["receipt_digest"] = forged_v1["receipt_digest"]
            rp_fw = self.write_json(td, "rec_v2_tampered_fw.json", tampered_fw)
            r_fw = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_fw), "--json"])
            self.assertEqual(r_fw.returncode, 12, f"stdout={r_fw.stdout}\nstderr={r_fw.stderr}")
            fw_doc = json.loads(r_fw.stdout)
            self.assertEqual(len(fw_doc["recoveries"]), 1)
            self.assertEqual(fw_doc["recoveries"][0]["outcome"], "rejected_tampered_digest")
            self.assertFalse(fw_doc["recoveries"][0]["accepted"])

            # 13e: Wrapper overriding trusted_premise_count / exit_code / premises_consistent conflicts with verify_receipt
            for field, bad_val, inner_setup in (
                ("trusted_premise_count", 9, {}),
                ("exit_code", 1, {}),
                ("premises_consistent", False, {"premises_consistent": True}),
            ):
                vr_inner = copy.deepcopy(vr_v2)
                vr_inner.update(inner_setup)
                # Key order 1: outer field before verify_receipt
                conflict_a = {
                    "schema": "kova.verify.recovery.v1",
                    "receipt_id": f"rec-conflict-{field}-a",
                    "build_id": BUILD_ID_B_HEX,
                    field: bad_val,
                    "verify_receipt": vr_inner,
                }
                rp_ca = self.write_json(td, f"conflict_{field}_a.json", conflict_a)
                r_ca = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_ca), "--json"])
                self.assertEqual(r_ca.returncode, 2, f"{field} order A should fail parse: {r_ca.stdout} {r_ca.stderr}")
                self.assertIn(f"conflicting `{field}`", r_ca.stderr)

                # Key order 2: verify_receipt before outer field
                conflict_b = {
                    "schema": "kova.verify.recovery.v1",
                    "receipt_id": f"rec-conflict-{field}-b",
                    "build_id": BUILD_ID_B_HEX,
                    "verify_receipt": vr_inner,
                    field: bad_val,
                }
                rp_cb = self.write_json(td, f"conflict_{field}_b.json", conflict_b)
                r_cb = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_cb), "--json"])
                self.assertEqual(r_cb.returncode, 2, f"{field} order B should fail parse: {r_cb.stdout} {r_cb.stderr}")
                self.assertIn(f"conflicting `{field}`", r_cb.stderr)

            # 13f: Stripped v2 receipt carrying only malformed `evidence` or `targets` + forged v1 digest -> fail-closed
            for v2_only_field in ("evidence", "targets"):
                malformed_v2 = copy.deepcopy(vr_v2_batch)
                malformed_v2.pop("tcb", None)
                malformed_v2.pop("framework_digest", None)
                malformed_v2.pop("framework_model", None)
                malformed_v2.pop("evidence", None)
                malformed_v2.pop("targets", None)
                malformed_v2[v2_only_field] = 123
                malformed_v2["receipt_digest"] = forged_v1["receipt_digest"]
                rp_mal = self.write_json(td, f"rec_v2_malformed_{v2_only_field}.json", malformed_v2)
                r_mal = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_mal), "--json"])
                self.assertEqual(r_mal.returncode, 12, f"{v2_only_field} stdout={r_mal.stdout}\nstderr={r_mal.stderr}")
                m_doc = json.loads(r_mal.stdout)
                self.assertEqual(len(m_doc["recoveries"]), 1)
                self.assertEqual(m_doc["recoveries"][0]["outcome"], "rejected_tampered_digest")
                self.assertFalse(m_doc["recoveries"][0]["accepted"])

            # 13g: Wrapper containing both `verify_receipt` and top-level `summary` or `invalidation` -> rejected in both key orders
            for obj_field, outer_val in (
                ("summary", {"functions": 1, "goals_total": 1, "goals_proved": 1, "trusted_premise_count": 9}),
                ("invalidation", {
                    "scope_digest": "1" * 64,
                    "config_digest": "2" * 64,
                    "source_digest": "3" * 64,
                    "dependency_digest": "4" * 64,
                    "certificate_digest": "5" * 64,
                    "invalidation_digest": "6" * 64,
                }),
            ):
                vr_inner = copy.deepcopy(vr_v2)
                wrap_a = {
                    "schema": "kova.verify.recovery.v1",
                    "receipt_id": f"rec-conflict-{obj_field}-a",
                    "build_id": BUILD_ID_B_HEX,
                    obj_field: outer_val,
                    "verify_receipt": vr_inner,
                }
                rp_oa = self.write_json(td, f"conflict_{obj_field}_a.json", wrap_a)
                r_oa = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_oa), "--json"])
                self.assertEqual(r_oa.returncode, 2, f"{obj_field} order A should fail parse: {r_oa.stdout} {r_oa.stderr}")
                self.assertIn(f"conflicting `{obj_field}`", r_oa.stderr)

                wrap_b = {
                    "schema": "kova.verify.recovery.v1",
                    "receipt_id": f"rec-conflict-{obj_field}-b",
                    "build_id": BUILD_ID_B_HEX,
                    "verify_receipt": vr_inner,
                    obj_field: outer_val,
                }
                rp_ob = self.write_json(td, f"conflict_{obj_field}_b.json", wrap_b)
                r_ob = self.run_kova(["verify", "reconcile", "--ledger", str(lp), "--recover", str(rp_ob), "--json"])
                self.assertEqual(r_ob.returncode, 2, f"{obj_field} order B should fail parse: {r_ob.stdout} {r_ob.stderr}")
                self.assertIn(f"conflicting `{obj_field}`", r_ob.stderr)

    # ── 14. Recovery Premise/Mode Sync & Bounded/Mode-B Honesty Invariant ────

    def test_14_recovery_premise_mode_sync_and_bounded_honesty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # 14a: PREMISED (trusted_premise_count=1, proof_mode="mode_b") recovered by unconditional PROVED
            prem_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "fact:orders::premised_fn",
                        "function": "orders::premised_fn",
                        "verify_verdict": "PREMISED",
                        "trusted_premise_count": 1,
                        "builtin_assume_count": 0,
                        "proof_mode": "mode_b",
                        "build_id": BUILD_ID_A_HEX,
                        "spec_version": "spec-v1",
                        "depends_on": [],
                        "runtime_protections": ["guard_p"],
                        "pco_facts": [{"kind": "no_overflow", "expr": "x >= 0"}],
                        "status": "quarantined_direct",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "violation under premise",
                    }
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_prem = self.write_json(td, "prem_ledger.json", prem_ledger)
            vr_proved = compute_receipt_integrity_v2(
                verdict="PROVED",
                status="proved",
                exit_code=0,
                trusted_premise_count=0,
                builtin_assume_count=0,
                target_functions=["orders::premised_fn"],
                salt="prem-to-proved",
            )
            rec_proved = make_recovery(
                receipt_id="rec-prem-to-proved",
                build_id=BUILD_ID_B_HEX,
                spec_version="spec-v1",
                rule_version="",
                impl_version="",
                model_id="",
                model_version="",
                target_fact_ids=["fact:orders::premised_fn"],
                verify_receipt=vr_proved,
            )
            rp_proved = self.write_json(td, "rec_proved.json", rec_proved)
            out_ledger = td / "out_prem_recovered.json"
            eff_facts = td / "eff_prem_recovered.json"
            r_rec = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(lp_prem),
                "--recover", str(rp_proved),
                "--out-ledger", str(out_ledger),
                "--emit-effective-facts", str(eff_facts),
                "--json",
            ])
            self.assertEqual(r_rec.returncode, 0, f"stdout={r_rec.stdout}\nstderr={r_rec.stderr}")
            rec_doc = json.loads(r_rec.stdout)
            f_rec = self.fact_map(rec_doc)["fact:orders::premised_fn"]
            self.assertEqual(f_rec["status"], "active")
            self.assertEqual(f_rec["trusted_premise_count"], 0)
            self.assertEqual(f_rec["builtin_assume_count"], 0)
            self.assertEqual(f_rec["proof_mode"], "exact")
            self.assertTrue(f_rec["strong_guarantee_allowed"])

            self.assertTrue(rec_doc["proved"])
            eff_doc = json.loads(eff_facts.read_text(encoding="utf-8"))
            self.assertEqual([fn["function"] for fn in eff_doc["functions"]], ["orders::premised_fn"])

            # Round-trip reload of out_ledger MUST be 100% idempotent
            eff_rt = td / "eff_roundtrip.json"
            r_rt = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(out_ledger),
                "--emit-effective-facts", str(eff_rt),
                "--json",
            ])
            self.assertEqual(r_rt.returncode, 0, f"stdout={r_rt.stdout}\nstderr={r_rt.stderr}")
            rt_doc = json.loads(r_rt.stdout)
            f_rt = self.fact_map(rt_doc)["fact:orders::premised_fn"]
            self.assertEqual(f_rt["status"], "active")
            self.assertEqual(f_rt["trusted_premise_count"], 0)
            self.assertEqual(f_rt["proof_mode"], "exact")
            self.assertTrue(f_rt["strong_guarantee_allowed"])
            self.assertTrue(rt_doc["proved"])
            eff_rt_doc = json.loads(eff_rt.read_text(encoding="utf-8"))
            self.assertEqual([fn["function"] for fn in eff_rt_doc["functions"]], ["orders::premised_fn"])

            # 14b: PROVED with proof_mode="bounded" -> strong_guarantee_allowed == False & excluded from effective_facts
            bounded_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "fact:orders::bounded_fn",
                        "function": "orders::bounded_fn",
                        "verify_verdict": "PROVED",
                        "trusted_premise_count": 0,
                        "builtin_assume_count": 0,
                        "proof_mode": "bounded",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard_b"],
                        "pco_facts": [{"kind": "no_overflow", "expr": "y >= 0"}],
                        "status": "active",
                    }
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_bnd = self.write_json(td, "bounded_ledger.json", bounded_ledger)
            eff_bnd = td / "eff_bounded.json"
            r_bnd = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(lp_bnd),
                "--emit-effective-facts", str(eff_bnd),
                "--json",
            ])
            self.assertEqual(r_bnd.returncode, 0, f"stdout={r_bnd.stdout}\nstderr={r_bnd.stderr}")
            bnd_doc = json.loads(r_bnd.stdout)
            f_bnd = self.fact_map(bnd_doc)["fact:orders::bounded_fn"]
            self.assertFalse(f_bnd["strong_guarantee_allowed"])
            self.assertFalse(bnd_doc["proved"])
            eff_bnd_doc = json.loads(eff_bnd.read_text(encoding="utf-8"))
            self.assertEqual(eff_bnd_doc["functions"], [])

    # ── 15. Diamond Partial Recovery Clears Stale Quarantine Root ────────────

    def test_15_diamond_partial_recovery_drops_recovered_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            diamond_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "R1",
                        "function": "fn_r1",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard_r1"],
                        "status": "quarantined_direct",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "r1 direct conflict",
                    },
                    {
                        "fact_id": "R2",
                        "function": "fn_r2",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard_r2"],
                        "status": "quarantined_direct",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "r2 direct conflict",
                    },
                    {
                        "fact_id": "C",
                        "function": "fn_c",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["R1", "R2"],
                        "runtime_protections": ["guard_c"],
                        "status": "quarantined_transitive",
                        "quarantine_roots": ["R1", "R2"],
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "transitive consumer of quarantined fact `R1`",
                    },
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_d = self.write_json(td, "diamond_ledger.json", diamond_ledger)
            rec_r1 = make_recovery(
                receipt_id="rec-r1-only",
                build_id=BUILD_ID_B_HEX,
                spec_version="",
                rule_version="",
                impl_version="",
                model_id="",
                model_version="",
                target_fact_ids=["R1"],
                verify_receipt=compute_receipt_integrity_v2(
                    target_functions=["fn_r1"],
                    salt="diamond-r1",
                ),
            )
            rp_r1 = self.write_json(td, "rec_r1.json", rec_r1)
            r_d = self.run_kova(["verify", "reconcile", "--ledger", str(lp_d), "--recover", str(rp_r1), "--json"])
            self.assertEqual(r_d.returncode, 12, f"stdout={r_d.stdout}\nstderr={r_d.stderr}")
            d_doc = json.loads(r_d.stdout)
            fmap = self.fact_map(d_doc)
            self.assertEqual(fmap["R1"]["status"], "active")
            self.assertEqual(fmap["R2"]["status"], "quarantined_direct")
            self.assertEqual(fmap["C"]["status"], "quarantined_transitive")
            self.assertEqual(fmap["C"]["quarantine_roots"], ["R2"])
            self.assertEqual(fmap["C"]["quarantine_reason"], "transitive consumer of quarantined fact `R2`")

    # ── 16. Two-Hop Chain Root Recovery & Out-Ledger Reload Round-Trip ───────

    def test_16_two_hop_root_recovery_preserves_consumer_reason_and_ledger_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            chain_ledger = {
                "schema": "kova.verify.conflict.ledger.v1",
                "facts": [
                    {
                        "fact_id": "R",
                        "function": "fn_r",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": [],
                        "runtime_protections": ["guard_r"],
                        "status": "quarantined_direct",
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "root direct conflict",
                    },
                    {
                        "fact_id": "M",
                        "function": "fn_m",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["R"],
                        "runtime_protections": ["guard_m"],
                        "status": "quarantined_transitive",
                        "quarantine_roots": ["R"],
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "transitive consumer of quarantined fact `R`",
                    },
                    {
                        "fact_id": "C",
                        "function": "fn_c",
                        "verify_verdict": "PROVED",
                        "build_id": BUILD_ID_A_HEX,
                        "depends_on": ["M"],
                        "runtime_protections": ["guard_c"],
                        "status": "quarantined_transitive",
                        "quarantine_roots": ["R"],
                        "quarantine_build_id": BUILD_ID_A_HEX,
                        "quarantine_reason": "transitive consumer of quarantined fact `R`",
                    },
                ],
                "preserved_witnesses": [],
                "generation_entries": [],
                "spec_inheritance_blocks": [],
            }
            lp_chain = self.write_json(td, "chain_ledger.json", chain_ledger)
            out_lp = td / "chain_after_r_recovered.json"
            rec_r = make_recovery(
                receipt_id="rec-chain-r-only",
                build_id=BUILD_ID_B_HEX,
                spec_version="",
                rule_version="",
                impl_version="",
                model_id="",
                model_version="",
                target_fact_ids=["R"],
                verify_receipt=compute_receipt_integrity_v2(
                    target_functions=["fn_r"],
                    salt="chain-r",
                ),
            )
            rp_r = self.write_json(td, "rec_chain_r.json", rec_r)
            r1 = self.run_kova([
                "verify", "reconcile",
                "--ledger", str(lp_chain),
                "--recover", str(rp_r),
                "--out-ledger", str(out_lp),
                "--json",
            ])
            self.assertEqual(r1.returncode, 12, f"stdout={r1.stdout}\nstderr={r1.stderr}")
            d1 = json.loads(r1.stdout)
            fmap1 = self.fact_map(d1)
            expected_m_reason = "upstream root recovered; consumer awaits its own fresh post-fix verification receipt"
            expected_c_reason = "awaiting non-active upstream: cannot restore consumer `C` while upstream dependency `M` remains `quarantined_transitive`"
            self.assertEqual(fmap1["R"]["status"], "active")
            self.assertEqual(fmap1["M"]["status"], "quarantined_transitive")
            self.assertEqual(fmap1["M"]["quarantine_roots"], [])
            self.assertEqual(fmap1["M"]["quarantine_reason"], expected_m_reason)
            self.assertEqual(fmap1["C"]["status"], "quarantined_transitive")
            self.assertEqual(fmap1["C"]["quarantine_roots"], [])
            self.assertEqual(fmap1["C"]["quarantine_reason"], expected_c_reason)

            # Reload --out-ledger in a subsequent reconcile call -> reasons must remain non-empty and exact
            r2 = self.run_kova(["verify", "reconcile", "--ledger", str(out_lp), "--json"])
            self.assertEqual(r2.returncode, 12, f"stdout={r2.stdout}\nstderr={r2.stderr}")
            d2 = json.loads(r2.stdout)
            fmap2 = self.fact_map(d2)
            self.assertEqual(fmap2["M"]["status"], "quarantined_transitive")
            self.assertEqual(fmap2["M"]["quarantine_roots"], [])
            self.assertEqual(fmap2["M"]["quarantine_reason"], expected_m_reason)
            self.assertEqual(fmap2["C"]["status"], "quarantined_transitive")
            self.assertEqual(fmap2["C"]["quarantine_roots"], [])
            self.assertEqual(fmap2["C"]["quarantine_reason"], expected_c_reason)

            # Recover M next -> C transitions cleanly to awaiting its own fresh post-fix receipt
            rec_m = make_recovery(
                receipt_id="rec-chain-m",
                build_id=BUILD_ID_B_HEX,
                spec_version="",
                rule_version="",
                impl_version="",
                model_id="",
                model_version="",
                target_fact_ids=["M"],
                verify_receipt=compute_receipt_integrity_v2(
                    target_functions=["fn_m"],
                    salt="chain-m",
                ),
            )
            rp_m = self.write_json(td, "rec_chain_m.json", rec_m)
            r3 = self.run_kova(["verify", "reconcile", "--ledger", str(out_lp), "--recover", str(rp_m), "--json"])
            self.assertEqual(r3.returncode, 12, f"stdout={r3.stdout}\nstderr={r3.stderr}")
            d3 = json.loads(r3.stdout)
            fmap3 = self.fact_map(d3)
            self.assertEqual(fmap3["M"]["status"], "active")
            self.assertEqual(fmap3["C"]["status"], "quarantined_transitive")
            self.assertEqual(fmap3["C"]["quarantine_roots"], [])
            self.assertEqual(fmap3["C"]["quarantine_reason"], expected_m_reason)

if __name__ == "__main__":
    unittest.main()
