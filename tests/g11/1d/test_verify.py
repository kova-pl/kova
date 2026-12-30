#!/usr/bin/env python3
"""G1D gate. Successful runs write machine-readable measurements to stdout."""
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest

from run_diff_matrix import ENV, KOVA, ROOT, matrix, run

MODEL = ROOT / "verify/g11"
ACTIONS = set("Observe Publish Adjust Reserve Transfer FailSpawn Park Wake Cancel Poll Yield "
              "Migrate Finish EnqueueCleanup RunCleanup Release RetireGeneration".split())
QUERIES = {
    "points": "Poll-witness Yield-witness Migrate-witness Cancel-witness Poll Yield Migrate Cancel unsafe-effects",
    "policy": "dispatch eligibility rejection yield park wake",
    "permits": "initial reserve transfer failed-publication retire stale-settlement release "
               "duplicate-release-witness duplicate-release wrong-generation target-shrink target-growth blocked-above-target",
    "cleanup": "enqueue finite-step completion rank",
    "fairness": "nonnegative progress-point interference forced-turn",
}
NEGATIVE = {"cleanup": ("no-execution", "Drain"), "fairness": ("unfair", "EventuallyServed")}


class ProofChecks(unittest.TestCase):
    evidence = {}

    @classmethod
    def setUpClass(cls):
        jar = Path(os.environ.get("KOVA_TLC_JAR") or os.environ.get("TLC_JAR")
                   or "/tmp/g11-tla2tools.jar").resolve(strict=True)
        ENV["KOVA_TLC_JAR"] = str(jar)
        cls.tmp = tempfile.TemporaryDirectory(prefix="g11-verification-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.work = Path(cls.tmp.name)
        cls.verifier = cls.work / "kova-verify"
        cls.tlc = ["java", "-cp", jar, "tlc2.TLC", "-workers", "1", "-cleanup", "-config"]
        cls.evidence.update(kova_version=run([KOVA, "--version"]).strip())
        run([KOVA, "build", "tools/kova_verify", "-o", cls.verifier])

    def test_models(self):
        manifests = {MODEL / f"g11-{name}.verify.json" for name in QUERIES}
        self.assertEqual(set(MODEL.glob("*.verify.json")), manifests)
        actions = set()
        results = {}
        for name in QUERIES:
            manifest = MODEL / f"g11-{name}.verify.json"
            actions.update(a["name"] for a in json.loads(manifest.read_text())["actions"])
            output = self.work / f"native-{name}"
            receipt = json.loads(run([self.verifier, "check", manifest, "--out", output,
                                      "--timeout-ms", "240000"], self.work))
            self.assertEqual(receipt["evidence_level"], "FINITE_MODEL_CHECKED")
            self.assertGreater(receipt["distinct_states"], 0)
            folder = self.work / name
            shutil.copytree(MODEL / name, folder)
            for file in ("System.tla", "System.cfg"):
                self.assertEqual((output / file).read_bytes(), (folder / file).read_bytes())
            module = name.title()
            config = "fair" if name == "fairness" else module
            log = run(self.tlc + [config + ".cfg", module + ".tla"], folder)
            self.assertIn("Model checking completed. No error has been found.", log)
            count = re.search(r"(\d+) distinct states found, 0 states left", log)
            self.assertIsNotNone(count, log[-1500:])
            results[name] = dict(classification="measured", native=receipt["distinct_states"],
                                 companion=int(count[1]))
            if name in NEGATIVE:
                negative, prop = NEGATIVE[name]
                trace = run(self.tlc + [negative + ".cfg", module + ".tla"], folder, 13)
                self.assertIn(f"Temporal property {prop} was violated", trace)
                self.assertIn("Stuttering", trace)
                negative_count = re.search(r"(\d+) distinct states found, 0 states left", trace)
                self.assertIsNotNone(negative_count, trace[-1500:])
                results[name]["counterexample"] = dict(
                    config=negative, violation=prop, exit=13, distinct_states=int(negative_count[1]),
                    classification="measured")
        self.assertEqual(actions, ACTIONS)
        self.evidence.update(models=results, tlc_version=receipt["tlc_version"])

    def test_induction(self):
        proofs = {}
        for name, labels in QUERIES.items():
            path, = MODEL.glob(name + "-*.smt2")
            result = run(["z3", path])
            checks = [(tag, "sat" if tag.endswith("-witness") else "unsat")
                      for tag in labels.split()]
            self.assertEqual(result.splitlines(), [line for pair in checks for line in pair])
            proofs[path.name] = dict(classification="proven",
                                     sat=[tag for tag, status in checks if status == "sat"],
                                     unsat=[tag for tag, status in checks if status == "unsat"])
        self.assertEqual(set(proofs), {p.name for p in MODEL.rglob("*.smt2")})
        self.evidence.update(proofs=proofs, z3_version=run(["z3", "--version"]).strip())

    def test_differential(self):
        rows = matrix()
        self.assertEqual(len(rows), 36)
        self.assertEqual(sum(r["status"] == "pass" for r in rows), 36)
        self.assertEqual({r["status"] for r in rows}, {"pass"})
        self.assertEqual({r["classification"] for r in rows}, {"measured"})
        self.assertEqual({(r["case"], r["backend"], r["opt"]) for r in rows
                          if r["case"] in ("F1", "F2", "F4") and r["backend"] == "TPC"},
                         {(f, "TPC", o) for f in ("F1", "F2", "F4") for o in ("-O0", "-O2")})
        f5 = [r for r in rows if r["case"] == "F5"]
        self.assertEqual({(r["backend"], r["opt"]) for r in f5},
                         {(b, o) for b in ("local", "pool", "TPC") for o in ("-O0", "-O2")})
        for row in f5:
            self.assertEqual(row["classification"], "measured")
            self.assertEqual(row["sidecar"]["caps"], row["point"]["caps"])
            self.assertTrue(row["point"]["caps"] & row["migrate"]["bit"])
            if row["backend"] == "pool":
                self.assertEqual(len(set(row["carrier_ids"])), 2)
                for metric in ("cpu_ns", "parked_ns", "ready_ns"):
                    self.assertGreater(row["sidecar"][metric], 0)
        self.evidence.update(matrix=rows)


if __name__ == "__main__":
    outcome = unittest.main(verbosity=2, exit=False)
    if not outcome.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(ProofChecks.evidence, indent=2))
