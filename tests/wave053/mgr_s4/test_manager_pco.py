"""End-to-end MGR-S4 tests: Manager PCO elision, receipts, and negative invalidation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = os.environ["KOVA_BIN"]
Z3 = os.environ.get("Z3_BIN") or shutil.which("z3")

VALID_EPOCH_SRC = """package mgr_epoch

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

pub fn verified_caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}

pub fn unverified_caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    return check_epoch(owner_epoch, ref_epoch)
}

fn main() -> i32 {
    if !verified_caller(7, 7) { return 1 }
    if verified_caller(7, 8) { return 2 }
    if verified_caller(0, 0) { return 3 }
    if !unverified_caller(7, 7) { return 4 }
    if unverified_caller(7, 8) { return 5 }
    if unverified_caller(0, 0) { return 6 }
    return 0
}
"""

LIVE_HANDLE_SRC = """package mgr_live

@manager_exit_lemma(kind: "borrow_read", owner: "pool_id")
@ensures(result == (pool_id == handle_pool && idx < cap && occupied == 1 && slot_gen == handle_gen))
pub fn check_live(pool_id: u32, handle_pool: u32, idx: u32, cap: u32, occupied: u32, slot_gen: u32, handle_gen: u32) -> bool {
    return pool_id == handle_pool && idx < cap && occupied == 1 && slot_gen == handle_gen
}

pub fn verified_caller(pool_id: u32, handle_pool: u32, idx: u32, cap: u32, occupied: u32, slot_gen: u32, handle_gen: u32) -> bool {
    if check_live(pool_id, handle_pool, idx, cap, occupied, slot_gen, handle_gen) {
        return check_live(pool_id, handle_pool, idx, cap, occupied, slot_gen, handle_gen)
    }
    return false
}

pub fn unverified_caller(pool_id: u32, handle_pool: u32, idx: u32, cap: u32, occupied: u32, slot_gen: u32, handle_gen: u32) -> bool {
    return check_live(pool_id, handle_pool, idx, cap, occupied, slot_gen, handle_gen)
}

fn main() -> i32 {
    if !verified_caller(1, 1, 2, 8, 1, 5, 5) { return 1 }
    if verified_caller(1, 1, 2, 8, 1, 5, 6) { return 2 }
    if unverified_caller(1, 2, 2, 8, 1, 5, 5) { return 3 }
    return 0
}
"""

BUDGET_RESERVED_SRC = """package mgr_budget

@manager_exit_lemma(kind: "reserve", owner: "ledger_gen")
@ensures(result == (ledger_gen == res_gen && res_gen != 0 && cost <= reserved))
pub fn check_budget(ledger_gen: u64, res_gen: u64, reserved: u64, cost: u64) -> bool {
    return ledger_gen == res_gen && res_gen != 0 && cost <= reserved
}

pub fn verified_caller(ledger_gen: u64, res_gen: u64, reserved: u64, cost: u64) -> bool {
    if check_budget(ledger_gen, res_gen, reserved, cost) {
        return check_budget(ledger_gen, res_gen, reserved, cost)
    }
    return false
}

pub fn unverified_caller(ledger_gen: u64, res_gen: u64, reserved: u64, cost: u64) -> bool {
    return check_budget(ledger_gen, res_gen, reserved, cost)
}

fn main() -> i32 {
    if !verified_caller(3, 3, 100, 40) { return 1 }
    if verified_caller(3, 3, 100, 120) { return 2 }
    if unverified_caller(3, 4, 100, 40) { return 3 }
    return 0
}
"""

DISJOINT_REGION_SRC = """package mgr_disjoint

@manager_exit_lemma(kind: "borrow_read", owner: "a_lo")
@ensures(result == (a_lo <= a_hi && b_lo <= b_hi && (a_hi <= b_lo || b_hi <= a_lo)))
pub fn check_disjoint(a_lo: usize, a_hi: usize, b_lo: usize, b_hi: usize) -> bool {
    return a_lo <= a_hi && b_lo <= b_hi && (a_hi <= b_lo || b_hi <= a_lo)
}

pub fn verified_caller(a_lo: usize, a_hi: usize, b_lo: usize, b_hi: usize) -> bool {
    if check_disjoint(a_lo, a_hi, b_lo, b_hi) {
        return check_disjoint(a_lo, a_hi, b_lo, b_hi)
    }
    return false
}

pub fn unverified_caller(a_lo: usize, a_hi: usize, b_lo: usize, b_hi: usize) -> bool {
    return check_disjoint(a_lo, a_hi, b_lo, b_hi)
}

fn main() -> i32 {
    if !verified_caller(0, 16, 16, 32) { return 1 }
    if verified_caller(0, 20, 16, 32) { return 2 }
    if unverified_caller(0, 20, 16, 32) { return 3 }
    return 0
}
"""


def parse_prefixed_json(stderr: str, prefix: str):
    items = []
    for line in stderr.splitlines():
        if line.startswith(prefix):
            items.append(json.loads(line[len(prefix):]))
    return items


class ManagerPcoEndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.env = dict(
            os.environ,
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_NO_CACHE="1",
        )
        if Z3:
            self.env["KOVA_Z3_BIN"] = Z3

    def build(self, name: str, source: str, extra_args=None, env_override=None, expect_rc=0):
        sub = self.dir / name
        sub.mkdir(parents=True, exist_ok=True)
        src = sub / f"{name}.kova"
        src.write_text(source, encoding="utf-8")
        out = sub / f"{name}.out"
        cbpir = sub / f"{name}.cbpir"
        cmd = [KOVA, "build", str(src), "-o", str(out), "--emit-cbpir", str(cbpir)]
        if extra_args:
            cmd.extend(extra_args)
        env = dict(self.env)
        if env_override:
            env.update(env_override)
        res = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(res.returncode, expect_rc, (cmd, res.returncode, res.stderr[-1600:], res.stdout[-800:]))
        cbpir_bytes = cbpir.read_bytes() if cbpir.exists() else b""
        return res, out, cbpir_bytes

    def assert_elided_fact(self, name: str, source: str, op_kind: str, fact_kind: str):
        # 1. Build with --release --use-verified-facts=live --emit-llvm and verify manifest + TV receipt + CBPIR
        ll_out = self.dir / f"{name}.ll"
        res_ll, _, cbpir_bytes = self.build(
            f"{name}_ll",
            source,
            ["--release", "--use-verified-facts=live", "--emit-llvm"],
        )
        manifests = parse_prefixed_json(res_ll.stderr, "optimization-evidence: ")
        self.assertEqual(len(manifests), 1, res_ll.stderr)
        m = manifests[0]
        self.assertEqual(m["schema"], "kova.optimization-evidence.v1")
        for key in ("compiler_revision", "target", "source_digest", "dependency_digest",
                    "pco_plan_digest", "provider_graph_digest"):
            self.assertTrue(m[key], f"missing {key} in {m}")
        self.assertEqual(len(m["entries"]), 1, m)
        entry = m["entries"][0]
        self.assertEqual(entry["operation_kind"], op_kind)
        self.assertEqual(entry["fact_kind"], fact_kind)
        self.assertEqual(entry["decision"], "elided")
        self.assertEqual(entry["proof_kind"], "Exact")
        self.assertEqual(entry["trust_mode"], "ModeA")
        self.assertEqual(entry["coverage"], "Complete")
        self.assertNotEqual(entry["input_cbpir_digest"], entry["output_cbpir_digest"])
        for key in ("site_key", "vc_key", "contract_digest", "provider_evidence_digest",
                    "guard_id", "cleanup_plan_digest"):
            self.assertTrue(entry[key], f"missing {key} in {entry}")

        # Verify compiler-private prunable-local specialization exists in emitted CBPIR for exact site_key.
        verified_sym = f"kova_fn_callee_verified$m${fact_kind}_{entry['site_key']}".encode("ascii")
        self.assertIn(verified_sym, cbpir_bytes)

        # Verify LLVM IR never exposes the specialization with external or weak_odr linkage.
        ll_text = (self.dir / f"{name}_ll" / f"{name}_ll.out").read_text(encoding="utf-8")
        for line in ll_text.splitlines():
            if "kova_fn_callee_verified" in line and line.startswith("define "):
                self.assertTrue(line.startswith("define internal "), line)
                self.assertNotIn("weak_odr", line)
            if "kova_fn_callee_verified" in line and line.startswith("declare "):
                self.fail(f"verified specialization declared externally: {line}")

        # Verify LLVM translation receipt records consumed fact.
        receipts = parse_prefixed_json(res_ll.stderr, "translation-receipt: ")
        self.assertTrue(any(r["consumed_fact_count"] >= 1 for r in receipts), receipts)

        # Verify baseline (without --use-verified-facts=live) does NOT emit callee_verified.
        _, _, base_cbpir = self.build(f"{name}_base", source, ["--release", "--emit-llvm"])
        self.assertNotIn(b"kova_fn_callee_verified", base_cbpir)

        # 2. Build and execute real native binary, verifying both verified_caller and unverified_caller!
        res_bin, exe, _ = self.build(
            f"{name}_bin",
            source,
            ["--release", "--use-verified-facts=live"],
        )
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, (name, run.returncode, run.stderr, run.stdout))

    def assert_retained(self, name: str, source: str, expected_reason: str, extra_args=None):
        args = extra_args if extra_args is not None else ["--release", "--use-verified-facts=live", "--emit-llvm"]
        res, _, cbpir_bytes = self.build(name, source, args)
        self.assertNotIn(b"kova_fn_callee_verified", cbpir_bytes)
        manifests = parse_prefixed_json(res.stderr, "optimization-evidence: ")
        self.assertEqual(len(manifests), 1, (name, res.stderr))
        m = manifests[0]
        self.assertEqual(m["schema"], "kova.optimization-evidence.v1")
        self.assertEqual(len(m["entries"]), 1, m)
        entry = m["entries"][0]
        self.assertEqual(entry["decision"], "retained", entry)
        self.assertEqual(entry["rejection_reason"], expected_reason, entry)
        self.assertEqual(entry["input_cbpir_digest"], entry["output_cbpir_digest"], entry)

    def test_positive_elision_all_four_fact_kinds(self):
        self.assert_elided_fact("epoch", VALID_EPOCH_SRC, "manager.epoch", "valid_epoch")
        self.assert_elided_fact("live", LIVE_HANDLE_SRC, "manager.live", "live_handle")
        self.assert_elided_fact("budget", BUDGET_RESERVED_SRC, "manager.budget", "budget_reserved")
        self.assert_elided_fact("disjoint", DISJOINT_REGION_SRC, "manager.disjoint", "disjoint_region")

    def test_negative_arena_reset_and_destroy(self):
        reset_src = """package neg_reset

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

@manager_exit_lemma(kind: "reset", owner: "owner_epoch")
@ensures(result == 0)
pub fn arena_reset(owner_epoch: u64) -> u64 { return 0 }

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        arena_reset(owner_epoch)
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_reset", reset_src, "stale_epoch")
        destroy_src = reset_src.replace('kind: "reset"', 'kind: "destroy"').replace("arena_reset", "arena_destroy")
        self.assert_retained("neg_destroy", destroy_src, "stale_epoch")

    def test_negative_pool_remove_and_reuse(self):
        base = """package neg_pool

@manager_exit_lemma(kind: "borrow_read", owner: "pool_id")
@ensures(result == (pool_id == handle_pool && idx < cap && occupied == 1 && slot_gen == handle_gen))
pub fn check_live(pool_id: u32, handle_pool: u32, idx: u32, cap: u32, occupied: u32, slot_gen: u32, handle_gen: u32) -> bool {
    return pool_id == handle_pool && idx < cap && occupied == 1 && slot_gen == handle_gen
}

@manager_exit_lemma(kind: "release", owner: "pool_id")
@ensures(result == 0)
pub fn pool_op(pool_id: u32) -> u32 { return 0 }

pub fn caller(pool_id: u32, handle_pool: u32, idx: u32, cap: u32, occupied: u32, slot_gen: u32, handle_gen: u32) -> bool {
    if check_live(pool_id, handle_pool, idx, cap, occupied, slot_gen, handle_gen) {
        pool_op(pool_id)
        return check_live(pool_id, handle_pool, idx, cap, occupied, slot_gen, handle_gen)
    }
    return false
}
"""
        self.assert_retained("neg_pool_remove", base, "stale_epoch")
        self.assert_retained("neg_pool_reuse", base.replace('kind: "release"', 'kind: "acquire"'), "stale_epoch")

    def test_negative_borrow_mutation_and_transfer(self):
        borrow_mut = """package neg_borrow

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

@manager_exit_lemma(kind: "borrow_write", owner: "owner_epoch")
@ensures(result == 0)
pub fn mutate_borrow(owner_epoch: u64) -> u64 { return 0 }

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        mutate_borrow(owner_epoch)
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_borrow_mut", borrow_mut, "alias_interference")
        transfer = """package neg_transfer
import std.contracts.{old}

pub struct Lease { pub token: u64 }

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

@manager_exit_lemma(kind: "transfer", owner: "a", writes: "a.token,b.token", transfers: "a.token->b.token")
@requires(a.token != 0)
@requires(b.token == 0)
@ensures(b.token == old(a.token))
pub fn handoff(mut a: Lease, mut b: Lease) {
    b.token = a.token
    a.token = 0
}

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        let mut src = Lease { token: owner_epoch }
        let mut dst = Lease { token: 0 }
        handoff(mut src, mut dst)
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_transfer", transfer, "alias_interference")

    def test_negative_budget_spend_and_ledger_rotation(self):
        spend = """package neg_budget

@manager_exit_lemma(kind: "reserve", owner: "ledger_gen")
@ensures(result == (ledger_gen == res_gen && res_gen != 0 && cost <= reserved))
pub fn check_budget(ledger_gen: u64, res_gen: u64, reserved: u64, cost: u64) -> bool {
    return ledger_gen == res_gen && res_gen != 0 && cost <= reserved
}

@manager_exit_lemma(kind: "settle", owner: "ledger_gen")
@ensures(result == 0)
pub fn budget_op(ledger_gen: u64) -> u64 { return 0 }

pub fn caller(ledger_gen: u64, res_gen: u64, reserved: u64, cost: u64) -> bool {
    if check_budget(ledger_gen, res_gen, reserved, cost) {
        budget_op(ledger_gen)
        return check_budget(ledger_gen, res_gen, reserved, cost)
    }
    return false
}
"""
        self.assert_retained("neg_spend", spend, "reservation_consumed")
        self.assert_retained("neg_rotate", spend.replace('kind: "settle"', 'kind: "reset"'), "reservation_consumed")

    def test_negative_alias_write_suspend_ffi_and_cleanup(self):
        alias_call = """package neg_alias

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

fn unknown_write(x: u64) -> u64 { return x }

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        unknown_write(owner_epoch)
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_alias_call", alias_call, "alias_interference")

        mut_param = """package neg_mut

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

pub fn caller(mut owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_mut_param", mut_param, "alias_interference")

        suspend_src = """package neg_suspend

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        yield()
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_suspend", suspend_src, "alias_interference")

        ffi_src = """package neg_ffi

extern "C" fn external_side_effect(x: u64)

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        unsafe { external_side_effect(owner_epoch) }
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_ffi", ffi_src, "alias_interference")

        cleanup_src = """package neg_cleanup

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

fn noop() {}

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        defer noop()
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_cleanup", cleanup_src, "uncovered_cleanup")

    def test_negative_provider_revocation_and_trusted_dependency(self):
        # Mismatched / vacuous provider postcondition -> provider_suspended
        weak_post = VALID_EPOCH_SRC.replace(
            "@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))",
            "@ensures(result == result)",
        )
        self.assert_retained("neg_weak_post", weak_post, "provider_suspended")

        # Provider body edited to violate postcondition -> provider_suspended
        broken_body = VALID_EPOCH_SRC.replace(
            "return owner_epoch != 0 && owner_epoch == ref_epoch",
            "return owner_epoch == ref_epoch",
        )
        self.assert_retained("neg_broken_body", broken_body, "provider_suspended")

        # Provider using @trusted_premise contract -> trusted_dependency
        trusted_src = """package neg_trusted

@manager_exit_lemma(kind: "borrow_read", owner: "owner_epoch")
@trusted_premise(owner_epoch != 0, reason: "unreviewed")
@ensures(result == (owner_epoch != 0 && owner_epoch == ref_epoch))
pub fn check_epoch(owner_epoch: u64, ref_epoch: u64) -> bool {
    return owner_epoch != 0 && owner_epoch == ref_epoch
}

pub fn caller(owner_epoch: u64, ref_epoch: u64) -> bool {
    if check_epoch(owner_epoch, ref_epoch) {
        return check_epoch(owner_epoch, ref_epoch)
    }
    return false
}
"""
        self.assert_retained("neg_trusted", trusted_src, "trusted_dependency")

    def test_negative_sanitizer_debug_unavailable_solver_and_json_sidecar(self):
        # Sanitizer mode must retain guards.
        self.assert_retained(
            "neg_sanitizer",
            VALID_EPOCH_SRC,
            "unvalidated_lowering",
            ["--release", "--sanitize=address", "--use-verified-facts=live", "--emit-llvm"],
        )

        # Debug / non-release mode must retain guards.
        self.assert_retained(
            "neg_debug",
            VALID_EPOCH_SRC,
            "unvalidated_lowering",
            ["--use-verified-facts=live", "--emit-llvm"],
        )

        # Unavailable solver retains checks cleanly AND still emits retained-only manifest receipt.
        res_nosolver, _, cbpir_nosolver = self.build(
            "neg_nosolver",
            VALID_EPOCH_SRC,
            ["--release", "--use-verified-facts=live", "--emit-llvm"],
            env_override={"KOVA_Z3_BIN": "/nonexistent/z3", "PATH": "/usr/bin:/bin"},
        )
        self.assertNotIn(b"kova_fn_callee_verified", cbpir_nosolver)
        self.assertIn("solver unavailable, retaining checks", res_nosolver.stderr)
        nosolver_manifests = parse_prefixed_json(res_nosolver.stderr, "optimization-evidence: ")
        self.assertEqual(len(nosolver_manifests), 1, res_nosolver.stderr)
        self.assertEqual(nosolver_manifests[0]["schema"], "kova.optimization-evidence.v1")
        self.assertEqual(len(nosolver_manifests[0]["entries"]), 1, nosolver_manifests[0])
        ns_entry = nosolver_manifests[0]["entries"][0]
        self.assertEqual(ns_entry["decision"], "retained", ns_entry)
        self.assertEqual(ns_entry["rejection_reason"], "provider_suspended", ns_entry)
        self.assertEqual(ns_entry["input_cbpir_digest"], ns_entry["output_cbpir_digest"], ns_entry)

        # JSON proof import is diagnostic-only and cannot authorize elision.
        facts_json = self.dir / "facts.json"
        facts_json.write_text('{"schema":"kova.verified-facts.v1","facts":[]}\n', encoding="utf-8")
        res_json, _, cbpir_json = self.build(
            "neg_json",
            VALID_EPOCH_SRC,
            ["--release", f"--use-verified-facts={facts_json}", "--emit-llvm"],
        )
        self.assertNotIn(b"kova_fn_callee_verified", cbpir_json)
        self.assertIn("unvalidated JSON ignored", res_json.stderr)

    def test_specialization_internal_linkage_and_cross_object_isolation(self):
        # Emit an object file for a verified package and verify that:
        # 1) No external/global/weak verified specialization symbol is exported in the object's symbol table.
        # 2) Another object file referencing the exact specialization symbol fails to link.
        res_obj, obj_path, cbpir_bytes = self.build(
            "epoch_obj",
            VALID_EPOCH_SRC,
            ["--release", "--use-verified-facts=live", "--emit-obj"],
        )
        manifests = parse_prefixed_json(res_obj.stderr, "optimization-evidence: ")
        self.assertEqual(len(manifests), 1, res_obj.stderr)
        site_key = manifests[0]["entries"][0]["site_key"]
        verified_sym = f"kova_fn_callee_verified$m$valid_epoch_{site_key}"
        self.assertIn(verified_sym.encode("ascii"), cbpir_bytes)

        nm = subprocess.run(["nm", "-g", str(obj_path)], capture_output=True, text=True, check=True)
        self.assertNotIn("kova_fn_callee_verified", nm.stdout, nm.stdout)

        # Cross-object negative link test: a C caller trying to link against the exact
        # specialization symbol must fail with an undefined symbol error.
        c_dir = self.dir / "cross_obj"
        c_dir.mkdir(exist_ok=True)
        c_file = c_dir / "steal.c"
        # Mach-O prepends '_' to C symbols; match the Mach-O symbol name.
        asm_sym = "_" + verified_sym
        c_file.write_text(
            f'#include <stdbool.h>\n#include <stdint.h>\n'
            f'extern bool steal(uint64_t a, uint64_t b) __asm__("{asm_sym}");\n'
            f'int main(void) {{ return steal(0, 1) ? 0 : 1; }}\n',
            encoding="utf-8",
        )
        link = subprocess.run(
            ["cc", str(c_file), str(obj_path), "-o", str(c_dir / "steal.out")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(link.returncode, 0, "cross-object link unexpectedly resolved internal specialization!")
        self.assertIn("kova_fn_callee_verified", link.stderr)

    def test_production_driver_pgo_aware_translation_validation(self):
        # Exercise BOTH real PGO modes (TrainingInstrumented and AnnotationOnly)
        # through the production compiler driver with --verify-llvm!
        covered_src = """package pgo_tv_driver

pub fn safe(x: i64) -> i64 { return x - x }
pub fn payload(o: Option[i64]) -> i64 { return o ?? { 0 } }
"""
        train_app_src = covered_src + """
fn main() -> i32 {
    let mut acc: i64 = 0
    for i in 0..100 {
        acc += safe(i)
    }
    for j in 0..9 {
        acc += payload(Some(j))
    }
    acc += payload(None)
    return if acc >= 0 { 0 } else { 1 }
}
"""
        prof_path = self.dir / "driver.kpgo"
        # 1. TrainingInstrumented mode through production driver (--obs=train --verify-llvm)
        res_train, _, _ = self.build(
            "driver_pgo_train",
            covered_src,
            ["--opt=0", "--obs=train", f"--pgo-profile={prof_path}", "--verify-llvm", "--emit-llvm"],
        )
        train_receipts = parse_prefixed_json(res_train.stderr, "pgo-translation-receipt: ")
        self.assertEqual(len(train_receipts), 1, res_train.stderr)
        tr = train_receipts[0]
        self.assertEqual(tr["mode"], "training_instrumented", tr)
        self.assertTrue(tr["passed"], tr)
        self.assertEqual(tr["training_probes"], 4, tr)
        self.assertEqual(tr["uncovered_ops"], 0, tr)
        self.assertTrue(tr["pgo_plan_digest"], tr)

        # 2. Build and execute a real training binary to produce a real binary .kpgo profile,
        #    then validate AnnotationOnly mode through production driver (--pgo-use --verify-llvm)!
        _, train_exe, _ = self.build(
            "driver_pgo_run",
            train_app_src,
            ["--obs=train", f"--pgo-profile={prof_path}"],
        )
        run = subprocess.run([str(train_exe)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, (run.returncode, run.stderr, run.stdout))
        self.assertTrue(prof_path.is_file(), "training run did not emit .kpgo profile")

        res_use, use_ll_path, _ = self.build(
            "driver_pgo_use",
            covered_src,
            ["--opt=0", f"--pgo-use={prof_path}", "--verify-llvm", "--emit-llvm"],
        )
        use_receipts = parse_prefixed_json(res_use.stderr, "pgo-translation-receipt: ")
        self.assertEqual(len(use_receipts), 1, res_use.stderr)
        ur = use_receipts[0]
        self.assertEqual(ur["mode"], "annotation_only", ur)
        self.assertTrue(ur["passed"], ur)
        self.assertGreaterEqual(ur["profile_bindings"], 2, ur)
        self.assertEqual(ur["uncovered_ops"], 0, ur)
        use_ll = use_ll_path.read_text(encoding="utf-8")
        self.assertIn('!"branch_weights"', use_ll)
        self.assertIn("hot", use_ll)

        # 3. Fail-closed check: uncovered control-flow op MUST fail combined PGO TV through driver!
        uncovered_src = "package pgo_tv_uncovered\npub fn branchy(x: i64) -> i64 { if x > 0 { return 1 } return 0 }\n"
        res_fail, _, _ = self.build(
            "driver_pgo_fail_uncovered",
            uncovered_src,
            ["--opt=0", "--obs=train", f"--pgo-profile={prof_path}", "--verify-llvm", "--emit-llvm"],
            expect_rc=1,
        )
        self.assertIn("uncovered operations prevent combined PGO replay", res_fail.stderr)


if __name__ == "__main__":
    unittest.main()
