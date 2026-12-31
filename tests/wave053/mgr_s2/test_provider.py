"""Exercise the live verifier, including --fn, across revisions of the same file."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
PROVIDER = """package provider

@manager_exit_lemma(kind: "release", owner: "ticket")
@requires(ticket > 0)
@ensures(result == 0)
pub fn release(ticket: i64) -> i64 { return 0 }

@ensures(result == 0)
pub fn caller(n: i64) -> i64 {
    if n > 0 { return release(n) }
    return 0
}
"""

UNSAFE = """package provider

@manager_exit_lemma(kind: "release", owner: "x")
@ensures(result == 0)
pub fn release(x: i64) -> i64 {
    return unsafe {
        @trusted_premise(x == 0, reason: "unreviewed")
        x
    }
}

@ensures(result == 0)
pub fn caller(n: i64) -> i64 { return release(n) }
"""

TRANSFER = """package provider
import std.contracts.{old}

pub struct Lease { pub token: i64 }

@manager_exit_lemma(kind: "transfer", owner: "a", writes: "a.token,b.token", transfers: "a.token->b.token")
@requires(a.token != 0)
@requires(b.token == 0)
@ensures(b.token == old(a.token))
pub fn handoff(mut a: Lease, mut b: Lease) {
    b.token = a.token
    a.token = 0
}
"""


class ManagerCertificates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "provider.kova"
        self.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                        KOVA_VERIFY_CACHE_DIR=str(self.path.parent / "cache"))

    def verify(self, source, name="caller", *args, status=0):
        self.path.write_text(source)
        cmd = [self.env["KOVA_BIN"], "verify", "--json", "--solver",
               self.env.get("Z3_BIN") or shutil.which("z3"), "--fn", name, *args, self.path]
        run = subprocess.run(cmd, cwd=ROOT, env=self.env, timeout=300, capture_output=True, text=True)
        self.assertEqual(run.returncode, status, (run.stderr[-1200:], run.stdout[-1200:]))
        report = json.loads(run.stdout)
        if status:
            self.assertFalse(report["manager_certificates"])
        return report

    def test_private_edit_rechecks_inlined_provider(self):
        receipt = self.path.with_suffix(".receipt.json")
        report = self.verify(PROVIDER, "caller", "--emit-receipt", receipt)
        first, = report["manager_certificates"]
        self.assertTrue(first["pco_eligible"] and first["unbounded"])
        self.assertEqual(first["proof_class"], "exact")
        edited = PROVIDER.replace("return 0 }", "return ticket - ticket }")
        self.verify(edited, "caller", "--check-receipt", receipt, status=11)
        second, = self.verify(edited)["manager_certificates"]
        self.assertEqual(first["contract_digest"], second["contract_digest"])
        for key in ("implementation_digest", "refinement_evidence_digest",
                    "theorem_digest", "client_evidence_digest"):
            self.assertNotEqual(first[key], second[key])
        renamed, = self.verify(PROVIDER.replace("ticket", "lease"))["manager_certificates"]
        self.assertEqual(first["contract_digest"], renamed["contract_digest"])
        stronger = PROVIDER.replace("@requires(ticket > 0)", "@requires(ticket >= 0)")
        changed, = self.verify(stronger)["manager_certificates"]
        self.assertNotEqual(first["contract_digest"], changed["contract_digest"])
        failed = self.verify(PROVIDER.replace("return 0 }", "return ticket }"), status=10)
        self.assertTrue(any(g["status"] == "failed" for g in failed["results"]))

    def test_inlined_body_stronger_than_contract(self):
        weak = PROVIDER.replace("result == 0", "result >= 0", 1)
        receipt = self.path.with_suffix(".receipt.json")
        old, = self.verify(weak, "caller", "--emit-receipt", receipt)["manager_certificates"]
        replacement = weak.replace("return 0 }", "return 1 }")
        provider, = self.verify(replacement, "release")["manager_certificates"]
        self.assertEqual(old["contract_digest"], provider["contract_digest"])
        self.verify(replacement, "caller", "--check-receipt", receipt, status=11)
        self.verify(replacement, status=10)

    def test_recursive_summary_preserves_conditional_theorem(self):
        recursive = PROVIDER.replace("@requires(ticket > 0)", """@requires(ticket > 0)
@decreases(ticket)""").replace("{ return 0 }", """{
    if ticket == 1 { return 0 }
    return release(ticket - 1)
}""")
        old, = self.verify(recursive)["manager_certificates"]
        new, = self.verify(recursive.replace("return 0 }", "return ticket - ticket }"))["manager_certificates"]
        self.assertNotEqual(old["implementation_digest"], new["implementation_digest"])
        for key in ("contract_digest", "theorem_digest", "client_evidence_digest"):
            self.assertEqual(old[key], new[key])

    def test_receipt_needs_independent_discharge(self):
        # Keep the solver executable, version, source, receipt and cache byte
        # identical. Only the ability to discharge queries changes.
        solver = self.path.with_name("solver")
        solver.write_text("""#!/bin/sh
case "$*" in
    *version*) ;;
    *) if test -f "$0.unavailable"; then exit 1; fi ;;
esac
exec "{}" "$@"
""".format(self.env.get("Z3_BIN") or shutil.which("z3")))
        solver.chmod(0o700)
        self.env["Z3_BIN"] = str(solver)
        receipt = self.path.with_suffix(".receipt.json")
        self.verify(PROVIDER, "caller", "--emit-receipt", receipt)
        checked = self.verify(PROVIDER, "caller", "--check-receipt", receipt)
        self.assertTrue(checked["receipt_fresh"])
        self.assertTrue(checked["manager_certificates"])
        solver.with_suffix(".unavailable").touch()
        rejected = self.verify(PROVIDER, "caller", "--check-receipt", receipt, status=11)
        self.assertFalse(rejected["receipt_fresh"])
        self.assertIn("Manager discharge", json.dumps(rejected))
        self.assertNotEqual(rejected["verdict"], "PROVED")

    def test_export_and_inconsistent_entry_cannot_attest(self):
        report = self.verify(PROVIDER, "caller", "--emit-only")
        self.assertFalse(report["manager_certificates"])
        report = self.verify(PROVIDER.replace("ticket > 0", "ticket != ticket"), "release", status=10)
        self.assertTrue(any(g["goal"] == "premise_consistency" and g["status"] == "failed"
                            for g in report["results"]))

    def test_warm_cache_cannot_override_revocation(self):
        first = self.verify(PROVIDER)
        second = self.verify(PROVIDER)
        self.assertEqual(first["manager_certificates"], second["manager_certificates"])
        self.assertEqual(second["function_cache_hits"], 0)
        self.assertEqual(second["vc_cache_hits"], 0)
        revoked = self.verify(PROVIDER, "caller", "--revoke-rule-version",
                              first["verifier_version"], status=10)
        self.assertIn("revoked Manager", revoked["results"][0]["detail"])

    def test_persisted_graph_and_receipt_require_live_matches(self):
        receipt = self.path.with_suffix(".receipt.json")
        cold = self.verify(PROVIDER, "caller", "--emit-receipt", receipt)
        self.assertEqual(cold["manager_cache_hits"], 0)
        saved = receipt.read_text()
        record, = json.loads(saved)["manager_proofs"]
        provider, = record["providers"]
        self.assertTrue(provider["discharged"])
        self.assertEqual(record["premises"], [])
        self.assertEqual(self.verify(PROVIDER)["manager_cache_hits"], 1)
        cache = Path(self.env["KOVA_VERIFY_CACHE_DIR"])
        entry, = [p for p in cache.glob("*.proof") if b"kova.manager.proof.v1" in p.read_bytes()]
        original = entry.read_bytes()
        entry.write_bytes(original.replace(b'"discharged":true', b'"discharged":false'))
        self.assertEqual(self.verify(PROVIDER)["manager_cache_hits"], 0)
        self.assertEqual(entry.read_bytes(), original)
        for digest in (provider["implementation_digest"], record["client"]["evidence_digest"]):
            receipt.write_text(saved.replace(digest, "0" * 64))
            invalid = self.verify(PROVIDER, "caller", "--check-receipt", receipt, status=11)
            self.assertIn("Manager certificate", json.dumps(invalid))
        receipt.write_text(saved.replace('"premises":[]', '"premises":[{}]'))
        self.verify(PROVIDER, "caller", "--check-receipt", receipt, status=11)

    def test_reviewed_premise_array_round_trip(self):
        self.approve(self.verify(UNSAFE, "release", status=10)["manager_tcb"][0])
        receipt = self.path.with_suffix(".receipt.json")
        cold = self.verify(UNSAFE, "release", "--emit-receipt", receipt)
        warm = self.verify(UNSAFE, "release")
        self.assertEqual(warm["manager_cache_hits"], 1)
        self.assertEqual(warm["manager_tcb"], cold["manager_tcb"])
        saved = receipt.read_text()
        self.assertEqual(json.loads(saved)["manager_proofs"][0]["premises"], cold["manager_tcb"])
        self.verify(UNSAFE, "release", "--check-receipt", receipt)
        receipt.write_text(saved.replace("audit-17", "audit-18"))
        self.verify(UNSAFE, "release", "--check-receipt", receipt, status=11)

    def test_premises_never_enter_client_solver(self):
        for name in ("release", "caller"):
            report = self.verify(UNSAFE, name, status=10)
            self.assertEqual([g["goal"] for g in report["results"]], ["translate"])
            self.assertIn("E1825", report["results"][0]["detail"])
            self.assertTrue(report["manager_tcb"])
            for row in report["manager_tcb"]:
                self.assertEqual(row["schema"], "kova.manager.tcb.v1")
                self.assertEqual(row["review_record"], "")
                self.assertEqual(row["reason"], "unreviewed")
                for key in ("premise_digest", "implementation_digest", "policy_digest", "dependent_vcs"):
                    self.assertRegex(row[key], r"^[a-f0-9]{64}$")
        clean = UNSAFE.replace('@trusted_premise(x == 0, reason: "unreviewed")', '').replace(
            "        x\n", "        0\n")
        self.assertTrue(self.verify(clean)["manager_certificates"])

    def approve(self, row):
        store = self.path.parent / "reviews"
        store.mkdir()
        record = store / "reviews.v1"
        record.write_text(f'kova.manager.reviews.v1\n{row["review_key"]} audit-17\n')
        self.env.update(KOVA_MANAGER_REVIEW_STORE=str(store),
                        KOVA_MANAGER_REVIEW_SHA256=hashlib.sha256(record.read_bytes()).hexdigest())
        return record

    def test_reviewed_premise_is_local_and_pinned(self):
        denied = self.verify(UNSAFE, "release", status=10)
        row, = denied["manager_tcb"]
        record = self.approve(row)
        result = self.verify(UNSAFE, "release")
        self.assertEqual(result["verdict"], "PREMISED")
        self.assertFalse(result["manager_certificates"][0]["pco_eligible"])
        self.assertTrue(result["manager_tcb"][0]["review_record"].endswith("/audit-17"))
        self.verify(UNSAFE, "caller", status=10)
        self.verify(UNSAFE.replace("unreviewed", "different"), "release", status=10)
        record.write_text(record.read_text().replace("17", "18"))
        self.verify(UNSAFE, "release", status=10)
        record.unlink()
        self.verify(UNSAFE, "release", status=10)

    def test_refinement_requires_explicit_evidence(self):
        for operation in ("yield()", "unsafe { yield() }", "defer cleanup()"):
            source = PROVIDER.replace("package provider", "package provider\nfn cleanup() {}")
            source = source.replace("{ return 0 }", "{ " + operation + "; return 0 }")
            self.verify(source, "release", status=10)
        helper = PROVIDER.replace("package provider", """package provider
fn unsafe_helper(mut x: i64) -> i64 { return unsafe { 0 } }""").replace(
            "{ return 0 }", "{ let mut y = ticket; return unsafe_helper(mut y) }")
        self.verify(helper, "release", status=10)
        # Even unused mutable storage cannot enter the scalar unsafe subset.
        bad = PROVIDER.replace("ticket: i64", "mut ticket: i64").replace(
            "return 0 }", "return unsafe { 0 } }").split("@ensures(result == 0)\npub fn caller")[0]
        self.verify(bad, "release", status=10)
        pointer = bad.replace("mut ticket: i64", "ticket: i64, ptr: *mut i64")
        self.verify(pointer, "release", status=10)

    def test_transfers_require_sender_revocation_and_reservation(self):
        self.assertTrue(self.verify(TRANSFER, "handoff")["manager_certificates"])
        for absent in ("a.token = 0", "@requires(b.token == 0)", "@requires(a.token != 0)"):
            bad = self.verify(TRANSFER.replace(absent, ""), "handoff", status=10)
            self.assertIn("linear handoff", bad["results"][0]["detail"])

    def test_transaction_routes_and_rollback(self):
        for kind, sender, receiver, guard, publish in (
            ("detach", "Pool", "Owned", "a", "a.generation = 0"),
            ("acquire", "Owned", "Slot", "b", "b.initialized = 1"),
            ("spawn", "ParentScope", "ChildScope", "", "b.accounted = 1\n    b.token = 0\n    b.accounted = 0"),
        ):
            with self.subTest(kind=kind):
                extra = "a.generation" if kind == "detach" else (
                    "b.initialized" if kind == "acquire" else "b.accounted")
                requires = (f"@requires({guard}.leases == 0)\n@requires({guard}.generation != 0)"
                            if guard else "@requires(b.accounted == 0)")
                if kind == "acquire":
                    requires += "\n@requires(b.initialized == 0)"
                source = f"""package provider
import std.contracts.{{old}}
import std.mem.{{ArenaMgr}}
pub struct Owned {{ pub token: i64 }}
pub struct Pool {{ pub token: i64, pub generation: i64, pub leases: i64 }}
pub struct Slot {{ pub token: i64, pub generation: i64, pub leases: i64, pub initialized: i64 }}
pub struct ParentScope {{ pub token: i64 }}
pub struct ChildScope {{ pub token: i64, pub accounted: i64 }}

@manager_exit_lemma(kind: "{kind}", owner: "a", writes: "a.token,b.token,{extra}", transfers: "a.token->b.token")
@requires(a.token != 0)
@requires(b.token == 0)
{requires}
@ensures(boundary_exit() != BoundaryExit.Cancel || b.token == 0)
@ensures(boundary_exit() != BoundaryExit.Error || a.token == old(a.token))
pub fn handoff(mut a: {sender}, mut b: {receiver}, fail: bool, arena: ArenaMgr) -> Result[i64, i64] {{
    with (mem: arena) {{ yield() }}
    b.token = a.token
    if fail {{ b.token = 0; return Err(1) }}
    a.token = 0
    {publish}
    return Ok(0)
}}
"""
                good = self.verify(source, "handoff")
                self.assertTrue(good["manager_certificates"])
                for bad in (source.replace("b.token = 0; ", ""), source.replace(publish, ""),
                            source.replace("a.token = 0", ""),
                            source.replace("if fail", "yield()\n    if fail"),
                            source.replace("if fail", "if fail { trap() }\n    if fail")):
                    rejected = self.verify(bad, "handoff", status=10)
                    self.assertIn("linear handoff", rejected["results"][0]["detail"])

    def test_caller_and_operation_bounds_are_independent(self):
        base = (ROOT / "tests/wave053/mgr_s1/exits.kova").read_text()
        for dimension in ("pages", "generations", "threads", "steps"):
            source = base + f"""
@requires({dimension} <= 9)
@ensures(result == 3)
pub fn caller(a: ArenaMgr, {dimension}: i64) -> i64 {{
    return loop_edges(a, 3)
}}
"""
            report = self.verify(source, "caller", "--unroll", "8", status=10)
            self.assertIn("caller bounds", report["results"][0]["detail"])
        self.assertTrue(self.verify(source, "caller", "--unroll", "9")["manager_certificates"])
        self.env["KOVA_VERIFY_MANAGER_STEPS"] = "10"
        self.verify(source, "caller", "--unroll", "9", status=10)
        del self.env["KOVA_VERIFY_MANAGER_STEPS"]
        provider = base.replace("limit", "steps").replace(
            "@requires(steps == 3)", "@requires(steps == 3)\n@requires(steps <= 9)") + """
@ensures(result == 3)
pub fn caller(a: ArenaMgr) -> i64 { return loop_edges(a, 3) }
"""
        report = self.verify(provider, "caller", "--unroll", "8", status=10)
        self.assertIn("operation bounds", report["results"][0]["detail"])

    def test_conjunctive_and_opaque_bounds(self):
        base = (ROOT / "tests/wave053/mgr_s1/exits.kova").read_text()
        caller = base + """
@requires(DEMAND)
@ensures(result == 3)
pub fn caller(a: ArenaMgr, steps: i64, condition: bool) -> i64 {
    return loop_edges(a, 3)
}
"""
        for demand in ("steps <= 9 && condition", "condition && (steps <= 9 && steps == 3)",
                       "steps < 10 && condition", "9 >= steps && condition",
                       "steps <= 3 || condition", "!(steps == 3)", "steps >= 3"):
            with self.subTest(demand=demand):
                report = self.verify(caller.replace("DEMAND", demand), "caller", "--unroll", "8", status=10)
                self.assertIn("caller bounds", report["results"][0]["detail"])

        valid = caller.replace("DEMAND", "(steps >= 0 && steps <= 8) && condition")
        self.assertTrue(self.verify(valid, "caller", "--unroll", "8")["manager_certificates"])

        provider = base.replace("limit", "steps").replace(
            "@requires(steps == 3)", "@requires(steps == 3 && (steps <= 9 && steps >= 0))") + """
@ensures(result == 3)
pub fn caller(a: ArenaMgr) -> i64 { return loop_edges(a, 3) }
"""
        report = self.verify(provider, "caller", "--unroll", "8", status=10)
        self.assertIn("operation bounds", report["results"][0]["detail"])

    def test_bounded_proofs_do_not_authorize_optimization(self):
        source = (ROOT / "tests/wave053/mgr_s1/exits.kova").read_text()
        row, = self.verify(source, "loop_edges")["manager_certificates"]
        self.assertEqual(row["proof_class"], "bounded")
        self.assertFalse(row["unbounded"] or row["pco_eligible"])
        self.assertGreaterEqual(row["max_steps"], 3)


if __name__ == "__main__":
    unittest.main()
