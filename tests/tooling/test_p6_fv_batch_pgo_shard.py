"""End-to-end regressions for the Stage-1 verification and PGO paths."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

SAMPLE = """package sample
@requires(x < 100)
@ensures(result == 0)
@ensures(result < 5)
@ensures(result <= 8)
pub fn safe(x: i64) -> i64 { return x - x }
fn main() {}
"""


class VerificationBatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "sample.kova"

    def verify(self, jobs, code=0):
        env = dict(os.environ, KOVA_VERIFY_JOBS=str(jobs),
                   KOVA_VERIFY_CACHE_DIR=str(self.root / f"proofs-{jobs}"),
                   KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache"))
        smt = self.root / "smt"
        smt.mkdir(exist_ok=True)
        # Export the scripts to bypass whole-function restoration on every run.
        # Disable live fact publication to exercise standalone VC reuse.
        # Authoritative sessions require solver provenance for every goal.
        proc = subprocess.run([KOVA, "verify", "--json", "--fn", "safe",
                               "--revoke-rule-version", "kova-verify-v2",
                               "--emit-smt2", smt, self.src], env=env,
                              capture_output=True, text=True, timeout=240)
        self.assertEqual(proc.returncode, code, (proc.stdout[-1500:], proc.stderr[-1500:]))
        return json.loads(proc.stdout)

    def compare(self, source, code):
        self.src.write_text(source)
        serial = self.verify(1, code)
        parallel = self.verify(4, code)
        self.assertEqual(serial["solver_telemetry"]["max_running"], 1)
        self.assertGreater(parallel["solver_telemetry"]["max_running"], 1)
        for report in (serial, parallel):
            for row in report["results"]:
                row.pop("elapsed_ms")
        for key in ("results", "targets", "status", "receipt_digest"):
            self.assertEqual(serial[key], parallel[key], key)
        return parallel

    def test_consistency_is_never_a_standalone_cache_hit(self):
        report = self.compare(SAMPLE, 0)
        self.assertEqual(report["solver_telemetry"]["launched"], len(report["results"]))
        warm = self.verify(4)
        premise, = (r for r in warm["results"] if r["kind"] == "premise_consistency")
        self.assertEqual((premise["raw_solver_verdict"], premise["status"]), ("sat", "proved"))
        self.assertEqual(warm["solver_telemetry"]["launched"], 1)
        self.assertEqual(warm["vc_cache_hits"], len(report["results"]) - 1)

    def test_contradiction(self):
        report = self.compare(SAMPLE.replace("x < 100", "x < x"), 10)
        premise, = (r for r in report["results"] if r["kind"] == "premise_consistency")
        self.assertEqual((premise["raw_solver_verdict"], premise["status"]), ("unsat", "failed"))
        self.assertIn("contradictory_premise", json.dumps(premise))

    def test_counterexample(self):
        report = self.compare(SAMPLE.replace("result < 5", "result == 5"), 10)
        failed, = (r for r in report["results"] if r["status"] == "failed")
        self.assertEqual(failed["raw_solver_verdict"], "sat")
        self.assertTrue(failed["counterexample"])


if __name__ == "__main__":
    unittest.main()
