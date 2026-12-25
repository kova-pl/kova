"""End-to-end tests for RFC-0024 (Genesis R4) `kova query --json` v3 semantic
contract (evidence honesty, public-vs-inferred separation, NOT_CHECKED, v2
backward compatibility) and `scripts/check_annotation_budget.py` curated
semantic annotation registry gate (no fixed numeric cap, no Python LOC ratchet).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
BIN = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).absolute()
BUDGET_SCRIPT = ROOT / "scripts" / "check_annotation_budget.py"


SAMPLE_V3_SOURCE = """\
@layer("domain.payments")
package demo.payments

import std.collections.{Vec}

pub enum WorkerState {
    Idle,
    Running,
    Closed,
}

@state_machine(
    field: state,
    initial: WorkerState.Idle,
    terminal: [WorkerState.Closed],
    transitions: [(Idle, Running), (Running, Closed)],
)
@unique
@invariant(self.limit >= 0)
pub struct Worker {
    pub state: WorkerState,
    pub limit: i64,
    @sensitive
    pub api_key_hash: i64,
}

impl Drop for Worker {
    fn drop(move self) -> void {
        return
    }
}

pub enum PushErr {
    Full(i64),
}

@unique
pub struct NonCopyItem {
    pub id: i64,
}

pub enum StructPayloadErr {
    Rejected { item: NonCopyItem },
}

impl Worker {
    @no_alloc
    @no_suspend
    @no_io
    @requires(self.limit >= 0)
    @ensures(result >= 0)
    @budget(max_heap_allocs: 0, max_stack_bytes: 256)
    pub fn start(mut self) -> i64 {
        if self.state == WorkerState.Idle {
            self.state = WorkerState.Running
        }
        return self.limit
    }

    @no_alloc
    pub fn push_reserved(mut self, move item: i64) -> Result[void, PushErr] {
        if self.limit <= 0 {
            return Err(PushErr.Full(item))
        }
        return Ok(())
    }

    @no_alloc
    pub fn push_struct_err(mut self, move item: NonCopyItem) -> Result[void, StructPayloadErr] {
        return Err(StructPayloadErr.Rejected { item: move item })
    }
}

pub struct CopyPoint {
    pub x: i64,
    pub y: i64,
}

@thread_bound
pub struct ThreadLocalBox {
    pub id: i64,
}

@pure
@no_alloc
@no_suspend
@no_panic
pub fn pure_add(a: i64, b: i64) -> i64 {
    return a + b
}

pub fn unannotated_add(a: i64, b: i64) -> i64 {
    return a + b
}

@effects_of(cb)
pub fn map_with_cb(x: i64, cb: scoped fn(i64) -> i64) -> i64 {
    return cb(x)
}

@no_suspend
pub trait Transformer {
    @effects_of(step)
    @secret(key)
    @lock_order(5)
    fn apply(self, key: i64, step: scoped fn(i64) -> i64) -> i64
}

pub fn io_alloc_fn(n: i64) -> i64 {
    let mut v = Vec[i64].with_capacity(4)
    v.push(n)
    println("logging")
    return v.len()
}

extern "C" fn extern_c_op(x: i64) -> i64

pub fn calls_opaque_extern(x: i64) -> i64 {
    return extern_c_op(x)
}

pub fn transitive_calls_opaque_extern(x: i64) -> i64 {
    return calls_opaque_extern(x)
}

@secret(token)
@untrusted(raw_req)
@sanitizes
@lock_order(2)
@requires(len_hint >= 0)
@ensures(result >= 0)
pub fn verify_token(token: i64, raw_req: i64, len_hint: i64) -> i64 {
    return len_hint
}
"""

BUDGET_FAIL_SOURCE = """\
package demo.fail_budget

import std.collections.{Vec}

@budget(max_heap_allocs: 0)
pub fn bad_alloc() -> i64 {
    let mut v = Vec[i64].with_capacity(8)
    v.push(1)
    return v.len()
}
"""

UNRESOLVED_CALLEE_SOURCE = """\
package demo.missing_deps

pub fn calls_missing(x: i64) -> i64 {
    return totally_missing_callee(x)
}

pub fn transitive_calls_missing(x: i64) -> i64 {
    return calls_missing(x)
}

@budget(max_stack_bytes: 256)
pub fn budgeted_calls_missing(x: i64) -> i64 {
    return calls_missing(x)
}
"""


class QueryV3ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not BIN.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {BIN}")

    def compiler_env(self) -> dict[str, str]:
        return dict(
            os.environ,
            KOVA_STD_DIR=str(ROOT / "std"),
        )

    def run_query(self, *args: str, status: int = 0) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [str(BIN), "query", *args],
            cwd=ROOT,
            env=self.compiler_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(res.returncode, status, res.stdout + res.stderr)
        return res

    def test_live_hir_effects_ownership_contracts_budgets_sm_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "payments.kova"
            src.write_text(SAMPLE_V3_SOURCE, encoding="utf-8")

            # 1. Pure function: 5D effect lattice + public guarantees vs inferred facts + evidence
            pure_res = json.loads(self.run_query("pure_add", "--file", str(src), "--json").stdout)
            self.assertEqual(pure_res["schema"], "kova.query.v3")
            self.assertEqual(pure_res["schema_version"], 3)
            self.assertTrue(pure_res["found"])
            self.assertEqual(pure_res["symbol"], "demo.payments.pure_add")
            self.assertEqual(pure_res["kind"], "fn")
            self.assertEqual(pure_res["layer"], "domain.payments")
            self.assertEqual(pure_res["evidence"]["source"], "live_hir")
            self.assertEqual(pure_res["evidence"]["freshness"], "FRESH")
            self.assertFalse(pure_res["evidence"]["stale"])
            self.assertEqual(pure_res["evidence"]["coverage"], "COMPLETE")
            self.assertEqual(len(pure_res["evidence"]["source_digest"]), 64)
            self.assertEqual(pure_res["evidence"]["missing_summaries"], [])
            self.assertEqual(pure_res["evidence"]["analyses"]["effects_public"], "CHECKED")
            self.assertEqual(pure_res["evidence"]["analyses"]["effects_inferred"], "CHECKED")
            self.assertEqual(pure_res["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")
            self.assertEqual(pure_res["effects"]["status"], "CHECKED")
            self.assertIn("pure", pure_res["effects"]["declared"])
            for dim in ("no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"):
                self.assertIn(dim, pure_res["effects"]["public_guarantees"])
                self.assertIn(dim, pure_res["effects"]["inferred_facts"]["guaranteed_no"])
                self.assertIn(dim, pure_res["effects"]["lattice"])
            self.assertEqual(pure_res["effects"]["inferred_facts"]["status"], "CHECKED")
            self.assertEqual(pure_res["effects"]["inferred_may"], [])
            self.assertEqual(
                [(p["name"], p["mode"]) for p in pure_res["ownership"]["params"]],
                [("a", "copy"), ("b", "copy")],
            )

            # 2. @effects_of(cb) + scoped fn qualifier
            poly_res = json.loads(self.run_query("map_with_cb", "--file", str(src), "--json").stdout)
            self.assertEqual(poly_res["effects"]["polymorphic_over"], ["cb"])
            self.assertIn("scoped(cb)", poly_res["effects"]["scoped_caps_required"])
            cb_param = next(p for p in poly_res["ownership"]["params"] if p["name"] == "cb")
            self.assertIn("scoped", cb_param.get("qualifiers", []))

            # 3. Trait itself + trait method @effects_of(step), @secret, @lock_order, copy mode, scoped qualifier, Self type
            trait_res = json.loads(self.run_query("Transformer", "--file", str(src), "--json").stdout)
            self.assertTrue(trait_res["found"])
            self.assertEqual(trait_res["kind"], "trait")
            self.assertEqual(trait_res["symbol"], "demo.payments.Transformer")
            self.assertIn("no_suspend", trait_res["effects"]["public_guarantees"])
            self.assertIn("no_suspend", trait_res["effects"]["lattice"])
            self.assertEqual(trait_res["evidence"]["coverage"], "PARTIAL")

            tr_res = json.loads(self.run_query("Transformer.apply", "--file", str(src), "--json").stdout)
            self.assertEqual(tr_res["kind"], "trait_method")
            self.assertEqual(tr_res["effects"]["polymorphic_over"], ["step"])
            self.assertIn("scoped(step)", tr_res["effects"]["scoped_caps_required"])
            self.assertEqual(tr_res["security"]["secret_params"], ["key"])
            self.assertEqual(tr_res["security"]["lock_order"], "5")
            tr_params = {p["name"]: p for p in tr_res["ownership"]["params"]}
            self.assertEqual(tr_params["self"]["type"], "Self")
            self.assertEqual(tr_params["key"]["mode"], "copy")
            self.assertIn("scoped", tr_params["step"].get("qualifiers", []))

            # 4. Allocating & I/O function must honestly report inferred_may (not empty lattice stub)
            io_res = json.loads(self.run_query("io_alloc_fn", "--file", str(src), "--json").stdout)
            self.assertEqual(io_res["effects"]["public_guarantees"], [])
            self.assertIn("may_io", io_res["effects"]["inferred_facts"]["may"])
            self.assertIn("may_alloc", io_res["effects"]["inferred_facts"]["may"])
            self.assertIn("may_io", io_res["effects"]["inferred_may"])
            self.assertIn("may_alloc", io_res["effects"]["inferred_may"])
            self.assertNotIn("no_io", io_res["effects"]["lattice"])
            self.assertNotIn("no_alloc", io_res["effects"]["lattice"])

            # 5. Method on @unique + @state_machine + @invariant struct with @requires/@ensures/@budget
            start_res = json.loads(self.run_query("Worker.start", "--file", str(src), "--json").stdout)
            self.assertEqual(start_res["symbol"], "demo.payments.Worker.start")
            self.assertEqual(start_res["kind"], "method")
            self.assertEqual(start_res["evidence"]["coverage"], "COMPLETE")
            self.assertEqual(start_res["ownership"]["kind"], "unique")
            self.assertTrue(start_res["ownership"]["is_unique"])
            self.assertEqual(start_res["ownership"]["destructor"], "Drop::drop")
            self.assertEqual(start_res["contracts"]["public_guarantees"]["requires"], ["self.limit >= 0"])
            self.assertEqual(start_res["contracts"]["public_guarantees"]["ensures"], ["result >= 0"])
            self.assertEqual(start_res["contracts"]["public_guarantees"]["invariants"], ["self.limit >= 0"])
            self.assertEqual(start_res["contracts"]["requires"], ["self.limit >= 0"])
            self.assertEqual(start_res["contracts"]["ensures"], ["result >= 0"])
            self.assertEqual(start_res["contracts"]["invariants"], ["self.limit >= 0"])
            self.assertEqual(start_res["contracts"]["verify_status"], "checked_static")
            self.assertEqual(start_res["contracts"]["formal_verify_status"], "NOT_CHECKED")
            self.assertTrue(start_res["budgets"]["declared"])
            self.assertEqual(start_res["budgets"]["max_heap_allocs"], 0)
            self.assertEqual(start_res["budgets"]["max_stack_bytes"], 256)
            self.assertFalse(start_res["budgets"]["allow_recursion"])
            self.assertEqual(start_res["budgets"]["status"], "checked_static")
            sm = start_res["state_machine"]
            self.assertIsNotNone(sm)
            self.assertEqual(sm["struct"], "Worker")
            self.assertEqual(sm["field"], "state")
            self.assertEqual(sm["initial"], "Idle")
            self.assertEqual(sm["terminal"], ["Closed"])
            self.assertEqual(
                sm["transitions"],
                [{"from": "Idle", "to": "Running"}, {"from": "Running", "to": "Closed"}],
            )
            self.assertIn("api_key_hash", start_res["security"]["sensitive_fields"])

            # 6. Move parameter returned in Result Err payload (tuple variant + struct-payload variant)
            push_res = json.loads(self.run_query("Worker.push_reserved", "--file", str(src), "--json").stdout)
            params = {p["name"]: p for p in push_res["ownership"]["params"]}
            self.assertEqual(params["self"]["mode"], "mut_borrow")
            self.assertEqual(params["item"]["mode"], "move")
            self.assertEqual(params["item"].get("on_err"), "returned_in_payload")

            struct_err_res = json.loads(
                self.run_query("Worker.push_struct_err", "--file", str(src), "--json").stdout
            )
            se_params = {p["name"]: p for p in struct_err_res["ownership"]["params"]}
            self.assertEqual(se_params["item"]["mode"], "move")
            self.assertEqual(se_params["item"].get("on_err"), "returned_in_payload")

            # 7. Struct ownership: Copy vs @thread_bound vs @unique + @state_machine
            worker_ty = json.loads(self.run_query("Worker", "--file", str(src), "--json").stdout)
            self.assertEqual(worker_ty["kind"], "struct")
            self.assertTrue(worker_ty["ownership"]["is_unique"])
            self.assertFalse(worker_ty["ownership"]["is_copy"])
            self.assertEqual(worker_ty["ownership"]["destructor"], "Drop::drop")
            self.assertEqual(worker_ty["contracts"]["invariants"], ["self.limit >= 0"])
            self.assertEqual(worker_ty["state_machine"]["struct"], "Worker")

            copy_ty = json.loads(self.run_query("CopyPoint", "--file", str(src), "--json").stdout)
            self.assertEqual(copy_ty["ownership"]["kind"], "value")
            self.assertFalse(copy_ty["ownership"]["is_unique"])
            self.assertTrue(copy_ty["ownership"]["is_copy"])
            self.assertIsNone(copy_ty["ownership"]["destructor"])
            self.assertIsNone(copy_ty["state_machine"])

            tb_ty = json.loads(self.run_query("ThreadLocalBox", "--file", str(src), "--json").stdout)
            self.assertTrue(tb_ty["ownership"]["is_thread_bound"])
            self.assertFalse(tb_ty["ownership"]["is_send"])
            self.assertFalse(tb_ty["ownership"]["is_sync"])

            # 8. Security annotations + lock_order + layer
            sec_res = json.loads(self.run_query("verify_token", "--file", str(src), "--json").stdout)
            self.assertEqual(sec_res["security"]["secret_params"], ["token"])
            self.assertEqual(sec_res["security"]["untrusted_params"], ["raw_req"])
            self.assertTrue(sec_res["security"]["sanitizes"])
            self.assertEqual(sec_res["security"]["lock_order"], "2")
            self.assertEqual(sec_res["layer"], "domain.payments")

            # 9. Batch mode & honest miss with evidence + suggestions
            batch_res = json.loads(
                self.run_query("pure_add", "CopyPoint", "--file", str(src), "--json").stdout
            )
            self.assertEqual(batch_res["schema"], "kova.query.v3")
            self.assertEqual(len(batch_res["queries"]), 2)
            self.assertEqual(batch_res["queries"][0]["symbol"], "demo.payments.pure_add")
            self.assertEqual(batch_res["queries"][1]["symbol"], "demo.payments.CopyPoint")

            miss_res = json.loads(self.run_query("pure_ad", "--file", str(src), "--json").stdout)
            self.assertEqual(miss_res["schema"], "kova.query.v3")
            self.assertFalse(miss_res["found"])
            self.assertEqual(miss_res["results"], [])
            self.assertEqual(miss_res["evidence"]["coverage"], "NONE")
            self.assertIn("symbol_not_found", miss_res["evidence"]["missing_summaries"])
            self.assertIn("pure_add", miss_res["suggestions"])

    def test_stale_and_expired_evidence_downgrades_to_not_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "payments.kova"
            src.write_text(SAMPLE_V3_SOURCE, encoding="utf-8")

            # Baseline query to obtain the live BLAKE3 source digest
            base = json.loads(self.run_query("Worker.start", "--file", str(src), "--json").stdout)
            digest = base["evidence"]["source_digest"]
            self.assertEqual(len(digest), 64)
            self.assertEqual(base["contracts"]["formal_verify_status"], "NOT_CHECKED")

            # Fresh matching evidence unlocks PROVED_Z3 cleanly
            ev_path = Path(tmp) / "verify_evidence.json"
            ev_path.write_text(
                json.dumps(
                    {
                        "source_digest": digest,
                        "expired": False,
                        "symbols": {
                            "demo.payments.Worker.start": {"contracts_formal": "PROVED_Z3"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            fresh = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(ev_path), "--json").stdout
            )
            self.assertEqual(fresh["evidence"]["freshness"], "FRESH")
            self.assertFalse(fresh["evidence"]["stale"])
            self.assertEqual(fresh["evidence"]["coverage"], "COMPLETE")
            self.assertEqual(fresh["contracts"]["formal_verify_status"], "PROVED_Z3")
            self.assertEqual(fresh["evidence"]["analyses"]["contracts_formal"], "PROVED_Z3")

            # Explicitly expired evidence MUST be marked STALE and downgraded to NOT_CHECKED
            expired_ev = Path(tmp) / "expired_evidence.json"
            expired_ev.write_text(
                json.dumps(
                    {
                        "source_digest": digest,
                        "expired": True,
                        "symbols": {"demo.payments.Worker.start": "PROVED_Z3"},
                    }
                ),
                encoding="utf-8",
            )
            exp_res = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(expired_ev), "--json").stdout
            )
            self.assertEqual(exp_res["evidence"]["freshness"], "STALE")
            self.assertTrue(exp_res["evidence"]["stale"])
            self.assertEqual(exp_res["evidence"]["coverage"], "PARTIAL")
            self.assertEqual(exp_res["contracts"]["formal_verify_status"], "NOT_CHECKED")
            self.assertEqual(exp_res["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")

            # Fail-closed per-symbol freshness=STALE, key-ordered status=STALE before contracts_formal,
            # and top-level freshness=MISSING must NEVER return PROVED_Z3
            for bad_payload, expected_fresh, expected_stale in [
                (
                    {
                        "source_digest": digest,
                        "symbols": {
                            "demo.payments.Worker.start": {
                                "freshness": "STALE",
                                "contracts_formal": "PROVED_Z3",
                            }
                        },
                    },
                    "STALE",
                    True,
                ),
                (
                    {
                        "source_digest": digest,
                        "symbols": {
                            "demo.payments.Worker.start": {
                                "status": "STALE",
                                "contracts_formal": "PROVED_Z3",
                            }
                        },
                    },
                    "STALE",
                    True,
                ),
                (
                    {
                        "source_digest": digest,
                        "freshness": "MISSING",
                        "symbols": {"demo.payments.Worker.start": "PROVED_Z3"},
                    },
                    "MISSING",
                    False,
                ),
            ]:
                fc_ev = Path(tmp) / "fail_closed_ev.json"
                fc_ev.write_text(json.dumps(bad_payload), encoding="utf-8")
                fc_res = json.loads(
                    self.run_query("Worker.start", "--file", str(src), "--evidence", str(fc_ev), "--json").stdout
                )
                self.assertEqual(fc_res["evidence"]["freshness"], expected_fresh)
                self.assertEqual(fc_res["evidence"]["stale"], expected_stale)
                self.assertEqual(fc_res["contracts"]["formal_verify_status"], "NOT_CHECKED")
                self.assertEqual(fc_res["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")

            # Modifying the source file invalidates the old evidence digest -> STALE + NOT_CHECKED
            src.write_text(SAMPLE_V3_SOURCE + "\n// edited after verify\n", encoding="utf-8")
            stale_res = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(ev_path), "--json").stdout
            )
            self.assertNotEqual(stale_res["evidence"]["source_digest"], digest)
            self.assertEqual(stale_res["evidence"]["evidence_digest"], digest)
            self.assertEqual(stale_res["evidence"]["freshness"], "STALE")
            self.assertTrue(stale_res["evidence"]["stale"])
            self.assertEqual(stale_res["evidence"]["coverage"], "PARTIAL")
            self.assertEqual(stale_res["contracts"]["formal_verify_status"], "NOT_CHECKED")
            self.assertEqual(stale_res["evidence"]["analyses"]["contracts_formal"], "NOT_CHECKED")

    def test_missing_summaries_and_missing_evidence_report_not_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "payments.kova"
            src.write_text(SAMPLE_V3_SOURCE, encoding="utf-8")

            base = json.loads(self.run_query("Worker.start", "--file", str(src), "--json").stdout)
            digest = base["evidence"]["source_digest"]

            # 1. Missing --evidence file -> freshness=MISSING, missing_summaries has verify_evidence
            missing_ev = Path(tmp) / "does_not_exist.json"
            miss_ev_res = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(missing_ev), "--json").stdout
            )
            self.assertEqual(miss_ev_res["evidence"]["freshness"], "MISSING")
            self.assertFalse(miss_ev_res["evidence"]["stale"])
            self.assertEqual(miss_ev_res["evidence"]["coverage"], "PARTIAL")
            self.assertIn("verify_evidence", miss_ev_res["evidence"]["missing_summaries"])
            self.assertEqual(miss_ev_res["contracts"]["formal_verify_status"], "NOT_CHECKED")

            # 2. Malformed --evidence JSON -> freshness=MISSING, NOT_CHECKED
            bad_ev = Path(tmp) / "bad_evidence.json"
            bad_ev.write_text("{not-valid-json", encoding="utf-8")
            bad_ev_res = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(bad_ev), "--json").stdout
            )
            self.assertEqual(bad_ev_res["evidence"]["freshness"], "MISSING")
            self.assertIn("verify_evidence", bad_ev_res["evidence"]["missing_summaries"])
            self.assertEqual(bad_ev_res["contracts"]["formal_verify_status"], "NOT_CHECKED")

            # 3. Fresh evidence file that omits the queried symbol -> formal_verify_summary missing
            partial_ev = Path(tmp) / "other_sym_evidence.json"
            partial_ev.write_text(
                json.dumps(
                    {
                        "source_digest": digest,
                        "symbols": {"demo.payments.pure_add": {"contracts_formal": "PROVED_Z3"}},
                    }
                ),
                encoding="utf-8",
            )
            missing_sym_res = json.loads(
                self.run_query("Worker.start", "--file", str(src), "--evidence", str(partial_ev), "--json").stdout
            )
            self.assertEqual(missing_sym_res["evidence"]["freshness"], "FRESH")
            self.assertFalse(missing_sym_res["evidence"]["stale"])
            self.assertEqual(missing_sym_res["evidence"]["coverage"], "PARTIAL")
            self.assertIn("formal_verify_summary", missing_sym_res["evidence"]["missing_summaries"])
            self.assertEqual(missing_sym_res["contracts"]["formal_verify_status"], "NOT_CHECKED")

            # 4. Calling an unresolved callee (direct AND transitive + @budget caller) -> callee_summaries + NOT_CHECKED
            unres_src = Path(tmp) / "missing_deps.kova"
            unres_src.write_text(UNRESOLVED_CALLEE_SOURCE, encoding="utf-8")
            for sym_name in ("calls_missing", "transitive_calls_missing", "budgeted_calls_missing"):
                unres_res = json.loads(
                    self.run_query(sym_name, "--file", str(unres_src), "--json").stdout
                )
                self.assertTrue(unres_res["found"])
                self.assertEqual(unres_res["evidence"]["coverage"], "PARTIAL")
                self.assertIn("callee_summaries", unres_res["evidence"]["missing_summaries"])
                self.assertEqual(unres_res["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
                self.assertEqual(unres_res["effects"]["inferred_facts"]["guaranteed_no"], [])
                self.assertEqual(unres_res["effects"]["lattice"], [])
                self.assertEqual(unres_res["evidence"]["analyses"]["effects_inferred"], "NOT_CHECKED")
                if sym_name == "budgeted_calls_missing":
                    self.assertEqual(unres_res["budgets"]["status"], "NOT_CHECKED")
                    self.assertEqual(unres_res["evidence"]["analyses"]["budgets"], "NOT_CHECKED")

            # 5. Calling an unannotated extern "C" function (direct AND transitive) -> missing callee_summaries, NOT_CHECKED
            for ext_sym in ("calls_opaque_extern", "transitive_calls_opaque_extern"):
                ext_caller = json.loads(
                    self.run_query(ext_sym, "--file", str(src), "--json").stdout
                )
                self.assertEqual(ext_caller["evidence"]["coverage"], "PARTIAL")
                self.assertIn("callee_summaries", ext_caller["evidence"]["missing_summaries"])
                self.assertEqual(ext_caller["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
                self.assertEqual(ext_caller["effects"]["inferred_facts"]["guaranteed_no"], [])

            # 6. Offline-index miss with valid --evidence distinguishes STALE (with evidence_digest) vs MISSING
            miss_valid = json.loads(
                self.run_query(
                    "TotallyNonExistentStdSym",
                    "--json",
                    "--schema=kova.query.v3",
                    "--evidence",
                    str(partial_ev),
                ).stdout
            )
            self.assertFalse(miss_valid["found"])
            self.assertEqual(miss_valid["evidence"]["source"], "offline_index")
            self.assertEqual(miss_valid["evidence"]["freshness"], "STALE")
            self.assertTrue(miss_valid["evidence"]["stale"])
            self.assertEqual(miss_valid["evidence"]["evidence_digest"], digest)
            self.assertIn("source_file_for_digest_check", miss_valid["evidence"]["missing_summaries"])

            miss_missing = json.loads(
                self.run_query(
                    "TotallyNonExistentStdSym",
                    "--json",
                    "--schema=kova.query.v3",
                    "--evidence",
                    str(missing_ev),
                ).stdout
            )
            self.assertFalse(miss_missing["found"])
            self.assertEqual(miss_missing["evidence"]["freshness"], "MISSING")
            self.assertFalse(miss_missing["evidence"]["stale"])
            self.assertIn("verify_evidence", miss_missing["evidence"]["missing_summaries"])

    def test_partial_coverage_and_public_vs_inferred_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "payments.kova"
            src.write_text(SAMPLE_V3_SOURCE, encoding="utf-8")

            # 1. Unannotated pure-body fn: public_guarantees MUST be empty while inferred_facts is CHECKED
            unann = json.loads(self.run_query("unannotated_add", "--file", str(src), "--json").stdout)
            self.assertEqual(unann["evidence"]["coverage"], "COMPLETE")
            self.assertEqual(unann["effects"]["public_guarantees"], [])
            self.assertEqual(unann["effects"]["declared"], [])
            self.assertEqual(unann["effects"]["inferred_facts"]["status"], "CHECKED")
            for dim in ("no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"):
                self.assertIn(dim, unann["effects"]["inferred_facts"]["guaranteed_no"])

            # 2. @effects_of polymorphic fn -> PARTIAL coverage & PARTIAL inferred_facts
            poly = json.loads(self.run_query("map_with_cb", "--file", str(src), "--json").stdout)
            self.assertEqual(poly["evidence"]["coverage"], "PARTIAL")
            self.assertEqual(poly["effects"]["status"], "PARTIAL")
            self.assertEqual(poly["effects"]["public_guarantees"], [])
            self.assertEqual(poly["effects"]["inferred_facts"]["status"], "PARTIAL")
            self.assertEqual(poly["effects"]["inferred_facts"]["guaranteed_no"], [])

            # 3. Bodyless trait method -> PARTIAL coverage, missing function_body, NOT_CHECKED body & formal contracts
            trm = json.loads(self.run_query("Transformer.apply", "--file", str(src), "--json").stdout)
            self.assertEqual(trm["evidence"]["coverage"], "PARTIAL")
            self.assertIn("function_body", trm["evidence"]["missing_summaries"])
            self.assertEqual(trm["effects"]["public_guarantees"], ["no_suspend"])
            self.assertEqual(trm["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
            self.assertEqual(trm["effects"]["inferred_facts"]["guaranteed_no"], [])
            self.assertEqual(trm["contracts"]["verify_status"], "none")
            self.assertEqual(trm["contracts"]["formal_verify_status"], "NOT_CHECKED")

            # 4. extern "C" declaration -> PARTIAL coverage, missing function_body, NOT_CHECKED
            ext = json.loads(self.run_query("extern_c_op", "--file", str(src), "--json").stdout)
            self.assertEqual(ext["evidence"]["coverage"], "PARTIAL")
            self.assertIn("function_body", ext["evidence"]["missing_summaries"])
            self.assertEqual(ext["effects"]["status"], "NOT_CHECKED")
            self.assertEqual(ext["effects"]["inferred_facts"]["status"], "NOT_CHECKED")

            # 5. Generic stdlib template (Vec.try_push) -> PARTIAL coverage, missing monomorphized_body
            try_push = json.loads(
                self.run_query("std.collections.Vec.try_push", "--json", "--schema=kova.query.v3").stdout
            )
            self.assertEqual(try_push["evidence"]["coverage"], "PARTIAL")
            self.assertIn("monomorphized_body", try_push["evidence"]["missing_summaries"])
            self.assertEqual(try_push["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
            self.assertEqual(try_push["effects"]["inferred_facts"]["guaranteed_no"], [])

    def test_failed_budget_and_contract_statuses_are_reported_honestly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "bad_budget.kova"
            src.write_text(
                BUDGET_FAIL_SOURCE
                + """
@budget(bogus_key: 10)
pub fn bad_budget_key() -> i64 { return 1 }

@requires(123)
@ensures(result >= 0)
pub fn bad_requires_type() -> i64 { return 1 }

@requires(nonexistent_var > 0)
pub fn bad_requires_unresolved() -> i64 { return 1 }

@invariant(self.val >= 0)
pub struct CleanInvariant {
    pub val: i64,
}
""",
                encoding="utf-8",
            )
            res = json.loads(self.run_query("bad_alloc", "--file", str(src), "--json").stdout)
            self.assertEqual(res["schema"], "kova.query.v3")
            self.assertTrue(res["budgets"]["declared"])
            self.assertEqual(res["budgets"]["max_heap_allocs"], 0)
            self.assertEqual(res["budgets"]["status"], "failed")
            self.assertEqual(res["evidence"]["analyses"]["budgets"], "FAILED")
            self.assertEqual(res["layer"], "demo.fail_budget")

            bogus = json.loads(self.run_query("bad_budget_key", "--file", str(src), "--json").stdout)
            self.assertTrue(bogus["budgets"]["declared"])
            self.assertEqual(bogus["budgets"]["status"], "failed")

            bad_req = json.loads(self.run_query("bad_requires_type", "--file", str(src), "--json").stdout)
            self.assertEqual(bad_req["contracts"]["verify_status"], "failed")
            self.assertEqual(bad_req["evidence"]["analyses"]["contracts_static"], "FAILED")

            bad_unres = json.loads(
                self.run_query("bad_requires_unresolved", "--file", str(src), "--json").stdout
            )
            self.assertEqual(bad_unres["contracts"]["verify_status"], "failed")

            # Clean struct invariant must NOT be poisoned by unrelated package errors
            clean_inv = json.loads(self.run_query("CleanInvariant", "--file", str(src), "--json").stdout)
            self.assertEqual(clean_inv["contracts"]["invariants"], ["self.val >= 0"])
            self.assertEqual(clean_inv["contracts"]["verify_status"], "checked_static")

    def test_stdlib_v3_semantic_contract_and_v2_v3_backwards_compatibility(self) -> None:
        # Full RFC-0024 semantic contract for stdlib symbol (and original query text preserved!)
        vec_v3 = json.loads(self.run_query("Vec", "--json", "--schema=kova.query.v3").stdout)
        self.assertEqual(vec_v3["schema"], "kova.query.v3")
        self.assertEqual(vec_v3["query"], "Vec")
        self.assertEqual(vec_v3["symbol"], "std.collections.Vec")
        self.assertEqual(vec_v3["ownership"]["destructor"], "Drop::drop")
        self.assertIn("evidence", vec_v3)

        # Batch stdlib v3 omits per-item schema/schema_version (consistent with --file batch)
        batch_std = json.loads(
            self.run_query("Vec", "HashMap", "--json", "--schema=kova.query.v3").stdout
        )
        self.assertEqual(batch_std["schema"], "kova.query.v3")
        self.assertEqual(len(batch_std["queries"]), 2)
        for qitem in batch_std["queries"]:
            self.assertNotIn("schema", qitem)
            self.assertNotIn("schema_version", qitem)
            self.assertIn("evidence", qitem)
            self.assertIn("results", qitem)
            self.assertIn("suggestions", qitem)

        std_v3 = json.loads(
            self.run_query("std.collections.Vec.push", "--json", "--schema=kova.query.v3").stdout
        )
        self.assertEqual(std_v3["schema"], "kova.query.v3")
        self.assertEqual(std_v3["schema_version"], 3)
        self.assertTrue(std_v3["found"])
        self.assertEqual(std_v3["symbol"], "std.collections.Vec.push")
        self.assertEqual(std_v3["layer"], "std.collections")
        self.assertIn("evidence", std_v3)
        self.assertIn("effects", std_v3)
        self.assertIn("ownership", std_v3)
        self.assertIn("contracts", std_v3)
        self.assertIn("budgets", std_v3)
        self.assertIn("security", std_v3)
        self.assertEqual(std_v3["ownership"]["destructor"], "Drop::drop")
        param_modes = {p["name"]: p["mode"] for p in std_v3["ownership"]["params"]}
        self.assertEqual(param_modes.get("value"), "move")
        self.assertIn("no_suspend", std_v3["effects"]["public_guarantees"])
        self.assertIn("no_suspend", std_v3["effects"]["lattice"])

        # Generic stdlib method returning moved value inside Result Err payload
        try_push_v3 = json.loads(
            self.run_query("std.collections.Vec.try_push", "--json", "--schema=kova.query.v3").stdout
        )
        self.assertEqual(try_push_v3["schema"], "kova.query.v3")
        self.assertTrue(try_push_v3["found"])
        self.assertTrue(try_push_v3["ownership"]["is_unique"])
        self.assertEqual(try_push_v3["ownership"]["destructor"], "Drop::drop")
        tp_params = {p["name"]: p for p in try_push_v3["ownership"]["params"]}
        self.assertEqual(tp_params["value"]["mode"], "move")
        self.assertEqual(tp_params["value"].get("on_err"), "returned_in_payload")

        # Relocated index-only fallback (no std/ source tree) keeps full v3 schema parity
        # AND honestly marks all unrun analyses as NOT_CHECKED + PARTIAL coverage!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_copy = root / "bin" / BIN.name
            bin_copy.parent.mkdir(parents=True)
            shutil.copy2(BIN, bin_copy)
            for dep in BIN.resolve().parent.glob("*"):
                if dep.suffix in (".dll", ".dylib", ".so") and dep.is_file():
                    shutil.copy2(dep, bin_copy.parent / dep.name)
            idx_dir = root / "index"
            idx_dir.mkdir()
            src_idx = BIN.resolve().parent / "index" / "std_query.index"
            shutil.copyfile(src_idx, idx_dir / "std_query.index")
            missing = str(root / "missing")
            rel_env = dict(os.environ, KOVA_STD_DIR=missing)
            rel_env.pop("KOVA_STD_SYSROOT", None)
            rel_res = subprocess.run(
                [str(bin_copy), "query", "std.collections.Vec.push", "--json", "--schema=kova.query.v3"],
                cwd=root,
                env=rel_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(rel_res.returncode, 0, rel_res.stdout + rel_res.stderr)
            rel_data = json.loads(rel_res.stdout)
            self.assertEqual(rel_data["schema"], "kova.query.v3")
            self.assertTrue(rel_data["found"])
            self.assertEqual(rel_data["evidence"]["source"], "offline_index")
            self.assertEqual(rel_data["evidence"]["coverage"], "PARTIAL")
            self.assertIsNone(rel_data["evidence"]["source_digest"])
            for ms in ("live_hir", "inferred_effects", "contracts", "budgets", "state_machine"):
                self.assertIn(ms, rel_data["evidence"]["missing_summaries"])
            self.assertEqual(rel_data["effects"]["inferred_facts"]["status"], "NOT_CHECKED")
            self.assertEqual(rel_data["contracts"]["verify_status"], "NOT_CHECKED")
            self.assertEqual(rel_data["contracts"]["formal_verify_status"], "NOT_CHECKED")
            self.assertEqual(rel_data["budgets"]["status"], "NOT_CHECKED")
            self.assertEqual(rel_data["evidence"]["analyses"]["effects_inferred"], "NOT_CHECKED")
            self.assertEqual(rel_data["evidence"]["analyses"]["contracts_static"], "NOT_CHECKED")
            self.assertEqual(rel_data["evidence"]["analyses"]["budgets"], "NOT_CHECKED")
            self.assertIn("results", rel_data)
            self.assertIn("suggestions", rel_data)
            self.assertEqual(rel_data["ownership"]["destructor"], "Drop::drop")
            for k in ("is_unique", "is_copy", "is_send", "is_sync", "is_thread_bound"):
                self.assertIn(k, rel_data["ownership"])

        # Legacy v2 default stays byte-compatible in envelope & row shape
        v2 = json.loads(self.run_query("Vec", "--json").stdout)
        self.assertEqual(v2["schema_version"], 2)
        self.assertEqual(
            set(v2.keys()),
            {"schema_version", "version", "fingerprint", "query", "layer", "results", "suggestions"},
        )
        self.assertNotIn("evidence", v2)
        self.assertNotIn("ownership", v2["results"][0])
        self.assertNotIn("effects", v2["results"][0])
        self.assertNotIn("contracts", v2["results"][0])

        # Legacy compact --schema=3 stays unchanged
        compact_v3 = json.loads(self.run_query("MemoryWriter", "--json", "--schema=3").stdout)
        self.assertEqual(compact_v3["schema_version"], 3)
        self.assertNotIn("evidence", compact_v3)
        self.assertEqual(compact_v3["results"][0]["ownership"], "unique")
        self.assertIn("data_movement", compact_v3["results"][0])
        self.assertIn("failure", compact_v3["results"][0])

        # Usage errors & conflicting flag rejections
        self.run_query("Vec", "--schema=kova.query.v3", status=2)
        self.run_query("Vec", "--file", status=2)
        self.run_query("Vec", "--evidence", status=2)
        self.run_query("Vec", "--json", "--evidence", "ev.json", status=2)
        self.run_query("Vec", "--json", "--semantic", "--schema=3", status=2)
        self.run_query("Vec", "--file", "nonexistent.kova", "--format=agent", status=2)


class AnnotationBudgetGateTests(unittest.TestCase):
    def run_gate(self, root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(BUDGET_SCRIPT), "--root", str(root), *extra],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def copy_repo_inputs(self, dst: Path) -> None:
        (dst / "docs").mkdir()
        (dst / "compiler").mkdir()
        shutil.copyfile(ROOT / "docs/annotations.md", dst / "docs/annotations.md")
        shutil.copyfile(ROOT / "compiler/kova_hir_model.kova", dst / "compiler/kova_hir_model.kova")
        shutil.copyfile(
            ROOT / "compiler/kova_hir_resolve_exports.kova",
            dst / "compiler/kova_hir_resolve_exports.kova",
        )

    def test_repo_passes_semantic_annotation_registry_gate(self) -> None:
        res = self.run_gate(ROOT, "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["passed"])
        self.assertEqual(data["mode"], "semantic_registry")
        self.assertIsNone(data["numeric_cap"])
        self.assertEqual(data["public_core_count"], 15)
        self.assertEqual(data["compiler_counts"]["core_builtin"], 15)

    def test_gate_has_no_python_loc_ratchet_and_no_numeric_cap(self) -> None:
        src = BUDGET_SCRIPT.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\b(loc|line_count|ratchet|python_loc)\b", src, re.IGNORECASE))
        self.assertNotIn('".py"', src)
        self.assertNotIn("'.py'", src)
        self.assertNotIn("PUBLIC_BUILTIN_BUDGET", src)
        self.assertNotIn("exceeding budget <= 15", src)

    def test_legitimate_declared_primitive_beyond_15_passes_without_numeric_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            self.copy_repo_inputs(fake)

            # Add a legitimate 16th core built-in primitive in docs, compiler, and semantic registry
            docs_src = (fake / "docs/annotations.md").read_text(encoding="utf-8")
            docs_src = docs_src.replace(
                "| `@unique` |",
                "| `@region_bound` | Orthogonal scoped memory region witness. |\n| `@unique` |",
                1,
            )
            (fake / "docs/annotations.md").write_text(docs_src, encoding="utf-8")

            hir_src = (fake / "compiler/kova_hir_model.kova").read_text(encoding="utf-8")
            hir_src = hir_src.replace(
                'str_eq(name, "state_machine")',
                'str_eq(name, "state_machine") || str_eq(name, "region_bound")',
                1,
            )
            (fake / "compiler/kova_hir_model.kova").write_text(hir_src, encoding="utf-8")

            reg_path = fake / "registry_overlay.json"
            reg_path.write_text(json.dumps({"extra_core_builtin": ["region_bound"]}), encoding="utf-8")

            res = self.run_gate(fake, "--registry", str(reg_path), "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            data = json.loads(res.stdout)
            self.assertTrue(data["passed"])
            self.assertIsNone(data["numeric_cap"])
            self.assertEqual(data["public_core_count"], 16)
            self.assertIn("region_bound", data["public_core_primitives"])

    def test_unregistered_primitive_is_caught_by_semantic_registry_review(self) -> None:
        # 1. Undeclared compiler primitive fails semantic registry review
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            self.copy_repo_inputs(fake)
            hir_src = (fake / "compiler/kova_hir_model.kova").read_text(encoding="utf-8")
            hir_src = hir_src.replace(
                'str_eq(name, "state_machine")',
                'str_eq(name, "state_machine") || str_eq(name, "adhoc_sneak")',
                1,
            )
            (fake / "compiler/kova_hir_model.kova").write_text(hir_src, encoding="utf-8")
            res = self.run_gate(fake, "--json")
            self.assertEqual(res.returncode, 1)
            data = json.loads(res.stdout)
            self.assertFalse(data["passed"])
            self.assertTrue(any("@adhoc_sneak" in err for err in data["errors"]))

        # 2. Undocumented/unregistered primitive added to docs/annotations.md also fails
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            self.copy_repo_inputs(fake)
            docs_src = (fake / "docs/annotations.md").read_text(encoding="utf-8")
            docs_src = docs_src.replace(
                "| `@unique` |",
                "| `@unregistered_doc_prim` | Unregistered primitive. |\n| `@unique` |",
                1,
            )
            (fake / "docs/annotations.md").write_text(docs_src, encoding="utf-8")
            res = self.run_gate(fake, "--json")
            self.assertEqual(res.returncode, 1)
            data = json.loads(res.stdout)
            self.assertFalse(data["passed"])
            self.assertTrue(any("@unregistered_doc_prim" in err for err in data["errors"]))

    def test_gate_blocks_eq_operator_multi_annotation_doc_and_retired_bypasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            self.copy_repo_inputs(fake)
            # Bypass attempt 1: `name == "sneaky_eq"` and retired `@proves` in kova_hir_model.kova
            hir_src = (fake / "compiler/kova_hir_model.kova").read_text(encoding="utf-8")
            hir_src = hir_src.replace(
                'str_eq(name, "state_machine")',
                'str_eq(name, "state_machine") || name == "sneaky_eq" || str_eq(name, "proves")',
                1,
            )
            (fake / "compiler/kova_hir_model.kova").write_text(hir_src, encoding="utf-8")
            # Bypass attempt 2: multiple annotations in one docs/annotations.md row
            docs_src = (fake / "docs/annotations.md").read_text(encoding="utf-8")
            docs_src = docs_src.replace(
                "| `@unique` |",
                "| `@unique` / `@sneaky_doc1` / `@sneaky_doc2` |",
                1,
            )
            (fake / "docs/annotations.md").write_text(docs_src, encoding="utf-8")
            res = self.run_gate(fake, "--json")
            self.assertEqual(res.returncode, 1)
            data = json.loads(res.stdout)
            self.assertFalse(data["passed"])
            self.assertTrue(any("@sneaky_eq" in err for err in data["errors"]))
            self.assertTrue(any("@proves" in err for err in data["errors"]))
            self.assertTrue(any("@sneaky_doc1" in err for err in data["errors"]))


if __name__ == "__main__":
    unittest.main()
