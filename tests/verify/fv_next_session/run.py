"""Run with KOVA_BIN pointing at the locally built Stage-1 driver."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __name__ == "__main__" and len(sys.argv) > 1 and Path(sys.argv[1]).is_dir():
    KOVA = str(Path(sys.argv.pop(1)).resolve() / "kova")
else:
    KOVA = os.environ["KOVA_BIN"]


class Session(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "example.kova"
        self.solver = self.root / "solver"
        self.calls = self.root / "calls"

    def verify(self, src, *args, code=0):
        self.src.write_text("package example\n" + src)
        cmd = [KOVA, "verify", str(self.src), "--json", *args]
        if self.solver.exists():
            cmd.extend(["--solver", str(self.solver)])
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=260,
                              env=dict(os.environ, KOVA_VERIFY_CACHE_DIR=str(self.root / "cache")))
        self.assertEqual(proc.returncode, code, (proc.stderr + proc.stdout)[-3000:])
        return json.loads(proc.stdout)

    def install(self, body):
        self.solver.write_text("#!/bin/sh\necho \"$@\" >> " + str(self.calls) +
                               "\nif [ \"$1\" = --version ]; then echo fixture; exit; fi\n" + body)
        self.solver.chmod(0o755)

    def test_reuse(self):
        self.install('exec z3 "$@"\n')
        src = """
@ensures(result == x)
fn callee(x: i32) -> i32 { return x }
@ensures(result == x)
fn caller(x: i32) -> i32 { return callee(x) }
fn unrelated() -> i32 { return 1 }
"""
        def caller(text):
            return self.verify(text, "--fn", "caller")

        cold = caller(src)
        calls = self.calls.read_text()
        self.assertIn("-smt2", calls)
        warm = caller(src)
        self.assertEqual(cold["receipt_digest"], warm["receipt_digest"])
        self.assertEqual(warm["function_cache_hits"], 1)
        self.assertEqual(caller(src.replace("return 1", "return 2"))["function_cache_hits"], 1)
        self.assertEqual(calls, self.calls.read_text())
        changed = caller(src.replace("result == x", "result >= x", 1))
        self.assertEqual(changed["function_cache_hits"], 0)
        self.assertNotEqual(calls, self.calls.read_text())

    def test_independent_vcs(self):
        self.install('exec z3 "$@"\n')
        src = """
@requires(x > 1)
@ensures(result > 0 && result == x)
fn positive(x: i32) -> i32 { return x }
"""
        cold = self.verify(src)
        warm = self.verify(src)
        self.assertEqual(warm["function_cache_hits"], 1)
        self.assertEqual(warm["receipt_digest"], cold["receipt_digest"])
        changed = self.verify(src.replace("result > 0", "result >= 1"))
        self.assertEqual(changed["function_cache_hits"], 0)
        self.assertEqual(changed["vc_cache_hits"], 0)
        for path in (self.root / "cache").glob("*.proof"):
            path.write_bytes(path.read_bytes()[:-1])
        before = self.calls.read_text()
        rerun = self.verify(src)
        self.assertEqual(rerun["function_cache_hits"] + rerun["vc_cache_hits"], 0)
        self.assertNotEqual(before, self.calls.read_text())

    def test_measure_invalidates_both_cache_levels(self):
        self.install('exec z3 "$@"\n')
        src = """
@requires(x >= 0 && x < 2147483647)
@ensures(result == x)
@decreases(x)
fn same(x: i32) -> i32 { return x }
"""
        self.verify(src)
        self.assertEqual(self.verify(src)["function_cache_hits"], 1)
        changed = self.verify(src.replace("@decreases(x)", "@decreases(x + 1)"))
        self.assertEqual(changed["function_cache_hits"], 0)
        self.assertEqual(changed["vc_cache_hits"], 0)

    def test_frame_and_solver_policy(self):
        src = "@ensures(result == x)\nfn same(x: i32) -> i32 { let y = x; return y }\n"
        self.verify(src)
        changed = src.replace("let y", "let mut y")
        for report in [self.verify(changed), self.verify(changed, "--rlimit", "1000000")]:
            self.assertEqual(report["function_cache_hits"] + report["vc_cache_hits"], 0)

    def test_no_diagnostic_hits(self):
        src = "@ensures(result == x)\nfn same(x: i32) -> i32 { return x }\n"
        for answer, code in [("echo timeout", 10), ("exit 1", 2), ("echo unknown", 10)]:
            self.install(answer + "\n")
            for _ in range(2):
                r = self.verify(src, code=code)
                self.assertEqual(r["function_cache_hits"] + r["vc_cache_hits"], 0)

    def test_failed_probe_disables_reuse(self):
        self.install('exec z3 "$@"\n')
        self.solver.write_text(self.solver.read_text().replace("echo fixture; exit;", "echo fixture; exit 1;"))
        src = "@ensures(result == x)\nfn same(x: i32) -> i32 { return x }\n"
        for _ in range(2):
            report = self.verify(src)
            self.assertEqual(report["function_cache_hits"] + report["vc_cache_hits"], 0)
        self.assertEqual(self.calls.read_text().count("--version"), 2)

    def test_failed_probe_rejects_receipt_reuse(self):
        self.install('exec z3 "$@"\n')
        self.solver.write_text(self.solver.read_text().replace("echo fixture; exit;", "echo fixture; exit 1;"))
        src = "@ensures(result == x)\nfn same(x: i32) -> i32 { return x }\n"
        receipt = self.root / "receipt.json"
        emitted = self.verify(src, "--emit-receipt", str(receipt))
        self.assertEqual(emitted["solver_version"], "unknown")
        checked = self.verify(src, "--check-receipt", str(receipt), code=11)
        self.assertEqual(checked["verdict"], "STALE")
        self.assertFalse(checked["receipt_fresh"])
        self.assertTrue(any("solver" in reason and "unknown" in reason
                            for reason in checked["stale_reasons"]))

    def test_model_deadline(self):
        self.install('case "$(cat)" in *get-value*) sleep 3 ;; esac; echo sat\n')
        report = self.verify("@ensures(result == x)\nfn wrong(x: i32) -> i32 { return 0 }\n",
                             "--timeout-ms", "150", "--replay-counterexamples", code=10)
        self.assertEqual(report["results"][0]["status"], "failed")
        self.assertIn("extraction: timeout", report["results"][0]["error"])
        budgets = [int(line.split("-t:")[1]) for line in self.calls.read_text().splitlines()
                   if "-t:" in line]
        self.assertEqual(len(budgets), 2)
        self.assertGreater(budgets[1], budgets[0])

    def test_no_cache_preserves_proof_and_repro_identity(self):
        self.install('exec z3 "$@"\n')
        facts = self.root / "facts.json"
        src = "@requires(x < 100)\n@ensures(result > x)\nfn bump(x: i32) -> i32 { return x + 1 }\n"
        cold = self.verify(src, "--emit-facts", str(facts))
        cold_facts = json.loads(facts.read_text())
        failing = "@ensures(result == x)\nfn wrong(x: i32) -> i32 { return 0 }\n"
        out = self.root / "repros"
        first = self.verify(failing, "--emit-repro", str(out), code=10)
        with patch.dict(os.environ, {"KOVA_NO_CACHE": "1"}):
            uncached = self.verify(src, "--emit-facts", str(facts))
            uncached_facts = json.loads(facts.read_text())
            second = self.verify(failing, "--emit-repro", str(out), code=10)
        self.assertEqual(cold["verified_fact_digest"], uncached["verified_fact_digest"])
        self.assertEqual(cold_facts["functions"], uncached_facts["functions"])
        self.assertEqual([r["vc_key"] for r in cold["results"]],
                         [r["vc_key"] for r in uncached["results"]])
        self.assertEqual([r["repro"] for r in first["results"]],
                         [r["repro"] for r in second["results"]])
        self.assertEqual(uncached["function_cache_hits"] + uncached["vc_cache_hits"], 0)

    def test_publication(self):
        src = """
@requires(x < 100)
@ensures(result > x)
fn bump(x: i32) -> i32 { return x + 1 }
"""
        path = self.root / "facts.json"
        receipt = self.root / "receipt.json"
        args = ["--emit-facts", str(path), "--emit-receipt", str(receipt)]
        report = self.verify(src, *args)
        original = path.read_bytes()
        item = json.loads(original)["functions"][0]["facts"][0]
        self.assertEqual(item["bit_width"], 32)
        self.assertEqual(len(item["site_key"]), 64)
        self.assertEqual(len(item["vc_key"]), 64)
        self.assertIn(item["vc_key"], [r["vc_key"] for r in report["results"]])
        self.assertEqual(json.loads(receipt.read_bytes())["verified_fact_digest"],
                         report["verified_fact_digest"])
        warm = self.verify(src, *args)
        self.assertEqual(warm["function_cache_hits"], 1)
        self.assertEqual(warm["results"][-1]["line"], report["results"][-1]["line"])
        self.assertEqual(original, path.read_bytes())
        self.verify(src, *args, "--revoke-rule-version", report["verifier_version"])
        self.assertEqual(json.loads(path.read_bytes())["functions"], [])
        bad = self.verify(src.replace("x < 100", "x < 0 && x > 1"), *args, code=10)
        self.assertIn("contradictory_premise", str(bad["results"]))
        self.assertEqual(json.loads(path.read_bytes())["functions"], [])

    def test_conflict_ledger_distinguishes_same_named_functions(self):
        functions = []
        for package in ("first", "second"):
            source = self.root / (package + ".kova")
            facts = self.root / (package + ".json")
            source.write_text(f"package {package}\n@requires(x < 100)\n"
                              "@ensures(result > x)\n"
                              "fn bump(x: i32) -> i32 { return x + 1 }\n")
            proc = subprocess.run([KOVA, "verify", str(source), "--json", "--emit-facts", str(facts)],
                                  text=True, capture_output=True, timeout=260)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            functions.extend(json.loads(facts.read_text())["functions"])
        self.assertEqual(len(functions), 2)
        self.assertNotEqual(functions[0]["function_identity"], functions[1]["function_identity"])
        self.assertNotEqual(functions[0]["facts"][0]["site_key"], functions[1]["facts"][0]["site_key"])
        combined = self.root / "combined.json"
        ledger = self.root / "ledger.json"
        def reconcile():
            combined.write_text(json.dumps({"schema": "kova.verify.facts.v1", "functions": functions}))
            return subprocess.run([KOVA, "verify", "reconcile", "--facts", str(combined),
                                   "--out-ledger", str(ledger), "--json"],
                                  text=True, capture_output=True, timeout=260)
        result = reconcile()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        records = json.loads(ledger.read_text())["facts"]
        self.assertEqual(len(records), 2)
        self.assertEqual(len({record["fact_id"] for record in records}), 2)
        self.assertEqual({record["pco_facts"][0]["site_key"] for record in records},
                         {item["facts"][0]["site_key"] for item in functions})
        observation = self.root / "observation.json"
        observation.write_text(json.dumps({"schema": "kova.obs.verify.observation.v1",
                                           "function": "bump", "violation_observed": True}))
        result = subprocess.run([KOVA, "verify", "reconcile", "--ledger", str(ledger),
                                 "--obs", str(observation), "--json"],
                                text=True, capture_output=True, timeout=260)
        self.assertEqual(json.loads(result.stdout)["decisions"][0]["sub_reason"],
                         "ambiguous_function_identity")
        for item in functions:
            del item["function_identity"]
        result = reconcile()
        self.assertEqual(result.returncode, 2)
        self.assertIn("ambiguous legacy function identity", result.stderr)

    def test_receipt_check_does_not_export_unrestored_facts(self):
        src = "@requires(x < 100)\n@ensures(result > x)\nfn bump(x: i32) -> i32 { return x + 1 }\n"
        facts = self.root / "facts.json"
        receipt = self.root / "receipt.json"
        self.verify(src, "--emit-facts", str(facts), "--emit-receipt", str(receipt))
        original = facts.read_bytes()
        self.assertTrue(json.loads(original)["functions"])
        checked = self.verify(src, "--check-receipt", str(receipt),
                              "--emit-facts", str(facts), code=11)
        self.assertFalse(checked["receipt_fresh"])
        self.assertTrue(any("verified_fact_digest" in reason for reason in checked["stale_reasons"]))
        self.assertEqual(facts.read_bytes(), original)

    def test_aggregate_replay(self):
        report = self.verify("""
struct Point { x: i32, y: bool }
enum Color { Red(i32), Blue }
@requires(xs.len() >= 1)
@ensures(result == 42)
fn wrong(p: Point, c: Color, v: Option[i32], a: [2]i32, xs: []i32) -> i32 {
    return xs[0]
}
""", "--replay-counterexamples", code=10)
        goal = next(r for r in report["results"] if r["status"] == "failed")
        self.assertEqual(goal["replay"]["status"], "confirmed")
        model = {b["name"]: b["value"] for b in goal["counterexample"]}
        self.assertEqual(model["xs.len"], "1")
        self.assertEqual(model["xs[0]"], "0")
        self.assertEqual(model["a[1]"], "0")
        self.assertEqual(model["p.x"], "0")
        self.assertEqual(model["v.is_some"], "false")
        self.assertEqual(model["c.Red.0"], "0")

    def test_replay_uses_verified_snapshot(self):
        # Simulate an editor saving the file while the solver is running.
        self.install('echo "package example" > "${0%/*}/example.kova"\nexec z3 "$@"\n')
        report = self.verify("""
@ensures(result == x)
fn wrong(x: i32) -> i32 { return 0 }
""", "--replay-counterexamples", code=10)
        self.assertEqual(self.src.read_text(), "package example\n")
        failed = next(r for r in report["results"] if r["status"] == "failed")
        self.assertEqual(failed["replay"]["status"], "confirmed")

    def test_durable_repro(self):
        src = """
fn unrelated() -> i32 {
    return 23
}
fn leaf() -> i32 { return 0 }
fn helper() -> i32 { return leaf() }
@requires(x > 0)
@ensures(result == x)
fn wrong(x: i32) -> i32 { return helper() }
"""
        out = self.root / "regressions"
        def generate():
            r = self.verify(src, "--emit-repro", str(out), code=10)
            goal = next(x for x in r["results"] if x["status"] == "failed")
            self.assertEqual(goal["repro"]["status"], "reproduced")
            meta = out / goal["repro"]["metadata"]
            test = out / goal["repro"]["test"]
            self.assertEqual(json.loads(meta.read_bytes())["status"], "reproduced")
            source = test.read_text()
            self.assertIn("let __rp_0: i32 = 1", source)
            self.assertNotIn("unrelated", source)
            self.assertIn("fn helper", source)
            self.assertIn("fn leaf", source)
            proc = subprocess.run([KOVA, "test", str(test)], capture_output=True, timeout=260)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"contract violation: @ensures(result == x)", proc.stderr + proc.stdout)
            return test.read_bytes(), meta.read_bytes()

        self.assertEqual(generate(), generate())

    def test_exact_site(self):
        out = self.root / "regressions"
        report = self.verify("""
fn unrelated() -> i32 {
    return 23
}
@ensures(result > x)
fn bump(x: i32) -> i32 { return x + 1 }
""", "--emit-repro=" + str(out), code=10)
        failed = next(r for r in report["results"] if r["status"] == "failed")
        self.assertEqual(failed["goal"], "overflow_add")
        self.assertEqual(failed["repro"]["status"], "reproduced")
        self.assertNotIn("unrelated", (out / failed["repro"]["test"]).read_text())
        # The two failing VCs replay the same input. Only the first guard
        # actually traps, so the second obligation must remain symbolic.
        report = self.verify("""
@ensures(result == 1)
@ensures(result == 2)
fn wrong(x: i32) -> i32 { return 0 }
""", "--emit-repro", str(out), code=10)
        failed = [r for r in report["results"] if r["status"] == "failed"]
        self.assertEqual([r["repro"]["status"] for r in failed], ["reproduced", "symbolic_only"])

    def test_identical_ensures_on_same_line_are_ambiguous(self):
        out = self.root / "regressions"
        report = self.verify("@ensures(result == 1) @ensures(result == 1)\n"
                             "fn wrong() -> i32 { return 0 }\n",
                             "--emit-repro", str(out), code=10)
        failed = [r for r in report["results"] if r["status"] == "failed"]
        self.assertEqual(len(failed), 2)
        self.assertEqual([r["repro"]["status"] for r in failed],
                         ["symbolic_only", "symbolic_only"])

    def test_deadline(self):
        self.install("""case "$(cat)" in
  *product*) sleep 0.09; echo unknown ;;
  *) echo unsat ;;
esac
""")
        report = self.verify("""
@ensures(result == x * y)
fn product(x: i32, y: i32) -> i32 { return x * y }
@ensures(result == x)
fn same(x: i32) -> i32 { return x }
""", "--timeout-ms", "150", code=10)
        goals = report["results"]
        self.assertEqual(goals[0]["status"], "timeout")
        self.assertIn("32-bit", goals[0]["error"])
        self.assertIn("x * y", goals[0]["error"])
        self.assertEqual(goals[-1]["status"], "proved")
        budgets = [int(line.split("-t:")[1]) for line in self.calls.read_text().splitlines()
                   if "-t:" in line]
        self.assertLess(budgets[1], budgets[0] - 50)
        self.assertGreater(budgets[-1], 120)


if __name__ == "__main__":
    unittest.main()
