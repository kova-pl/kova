import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from cli import test_kov1906_verify_obs_conflict as native

from tools.fv_verify.bmc_obs import compare, refund_capture, review
from tools.fv_verify import bmc_cancel, bmc_refund


class ObservationTests(unittest.TestCase):
    def test_cancellation(self):
        for variant in ("leak", "double"):
            capture = bmc_cancel.replay(variant)
            trace = capture["counterexamples"]["ownership"]
            self.compare_case(variant, trace, capture)
            missing = dict(capture, events=[e for e in capture["events"] if e != "suspend"])
            held = compare(variant, trace, capture["build"], missing)
            self.assertEqual(held["classification"], "unobserved")
            self.assertTrue(held["quarantined"])

    def test_refunds(self):
        cases = bmc_refund.export()["cases"]
        for variant in ("stale", "retry"):
            case = cases[variant]
            capture = refund_capture(variant, case)
            self.compare_case(variant, case["counterexamples"]["payout"], capture)

    def compare_case(self, variant, trace, capture):
        args = variant, trace, capture["build"]
        model = compare(*args)
        self.assertEqual(model["classification"], "model_violation")
        self.assertTrue(model["quarantined"])
        good = compare(*args, capture)
        self.assertEqual(good["classification"], "runtime_reproduction")
        self.assertFalse(good["quarantined"])
        for changes, kind in ((dict(events=capture["events"][:-1]), "unobserved"),
                              (dict(dropped=1), "unobserved"), (dict(decisions=[]), "unobserved"),
                              (dict(version=2), "model_deviation"),
                              (dict(version=None), "unobserved"),
                              (dict(build="another"), "model_deviation"),
                              (dict(outcome="clean"), "model_deviation"),
                              (dict(decisions=capture["decisions"][::-1]), "model_deviation")):
            damaged = dict(capture, **changes, token="sensitive")
            held = compare(*args, damaged)
            self.assertEqual(held["classification"], kind)
            self.assertTrue(held["quarantined"])
            self.assertNotIn("sensitive", str(held))
            with self.assertRaises(ValueError):
                review(held, *args, damaged)
            self.assertFalse(review(held, *args, capture)["proved"])
        with self.assertRaises(ValueError):
            compare(variant, dict(trace, steps=[]), capture["build"], capture)

        with self.assertRaises(ValueError):
            review(model, variant, trace, "other", dict(capture, build="other"))
        self.native_reconciliation(good, trace, capture["build"])

    def native_reconciliation(self, evidence, trace, build):
        # Pin the trace to a failed fact. A corroborating runtime failure cannot
        # contradict a proof that was never established.
        ledger = json.loads(native.BASE_LEDGER_PATH.read_text(encoding="utf-8"))
        fn = "bmc::" + evidence["case"]
        fact_id = "fact:" + fn
        fact = dict(ledger["facts"][-1], fact_id=fact_id, function=fn, goal=trace["goal"],
                    proposition=trace["goal"], verify_verdict=trace["verdict"],
                    verify_status=trace["status"], proof_mode="bounded", model_id=fn,
                    build_id=build, file="replay.kova", line=1, col=1,
                    fn_hir_fingerprint=evidence["trace"][:16])
        ledger["facts"].append(fact)
        observations = []
        for name in ("matched", "dropped", "drift"):
            witness = native.make_witness(witness_id=name + evidence["trace"],
                                          build_id=fact["build_id"], fn=fn, loc="replay.kova:1:1",
                                          bindings=[], bundle="sim", seq=evidence["depth"])
            observations.append(native.make_obs(
                observation_id=name, fact_id=fact_id, build_id=fact["build_id"], model_id=fn,
                input_domain="any", witness=witness, dropped_events=int(name == "dropped"),
                spec_version="spec-v2" if name == "drift" else "spec-v1"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            obs = Path(tmp) / "obs.json"
            path.write_text(json.dumps(ledger), encoding="utf-8")
            obs.write_text(json.dumps(dict(schema="kova.obs.verify.observation.v1",
                                           observations=observations)), encoding="utf-8")
            run = subprocess.run([native.find_kova_bin(), "verify", "reconcile", "--json",
                                  "--ledger", path, "--obs", obs], capture_output=True,
                                 encoding="utf-8", timeout=240)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        rows = {r["observation_id"]: r for r in result["decisions"]}
        self.assertEqual(rows["matched"]["proof_evidence_kind"], "counterexample")
        self.assertEqual(rows["matched"]["classification"], "non_proved_claim")
        self.assertTrue(rows["dropped"]["probe_degraded"])
        self.assertTrue(rows["drift"]["auto_inherit_blocked"])
        self.assertFalse(result["proved"])
        self.assertEqual(result["summary"]["quarantined_total"], 0)

    def test_missing_ledger_event_despite_intact_stdout(self):
        source = bmc_cancel.TEMPLATE.read_text(encoding="utf-8")
        for event in (7002, 7004):
            damaged = source.replace(f"sim.ledger.record({event}, 1, 1)", "")
            self.assertNotEqual(source, damaged)
            with self.assertRaises(ValueError):
                bmc_cancel.run_sim(damaged)
