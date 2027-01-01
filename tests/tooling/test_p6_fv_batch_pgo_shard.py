"""End-to-end regressions for the Stage-1 verification and PGO paths."""

import json
import os
from pathlib import Path
import shutil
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

    def test_rejected_vc_isolated_from_batch_siblings(self):
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / "batch_reject"
            source = Path(__file__).with_name("p6_vc_batch_reject.kova").resolve()
            proc = subprocess.run([KOVA, "build", "--opt=0", source, "-o", exe],
                                  cwd=work, capture_output=True, text=True, timeout=270)
            self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
            subprocess.run([exe], cwd=work, check=True, timeout=240)


class ProfilePlan(unittest.TestCase):
    def test_shard_tables(self):
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / "shards"
            source = Path(__file__).with_name("p6_pgo_shard.kova").resolve()
            proc = subprocess.run([KOVA, "build", "--opt=0", source, "-o", exe],
                                  cwd=work, capture_output=True, text=True, timeout=270)
            self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
            subprocess.run([exe], cwd=work, check=True, timeout=240)

    @unittest.skipUnless(shutil.which("cc") and shutil.which("nm"), "requires cc and nm")
    def test_v2_only_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            obj = Path(tmp) / "collector.o"
            for legacy in (True, False):
                flags = [] if legacy else ["-DKOVA_KPGO_DISABLE_V1_COMPAT"]
                subprocess.run(["cc", "-std=c11", "-Iruntime/abi/include", *flags, "-c",
                                "runtime/obs/kpgo.c", "-o", obj], cwd=ROOT, check=True, timeout=240)
                output = subprocess.check_output(["nm", obj], text=True, timeout=240)
                symbols = {line.split()[-1].lstrip("_") for line in output.splitlines() if line.strip()}
                for name in ("kova_train_hit", "kova_train_register", "kova_train_export"):
                    self.assertEqual(name in symbols, legacy, name)
                self.assertTrue({"kpgo_finish", "kova_train_export_v2"} <= symbols)

    def test_explicit_replay_schema_and_bridge(self):
        source = (ROOT / "compiler/llvm_ir_tv.kova").read_text()
        self.assertNotIn("keel_llvm_bridge_", source)
        self.assertIn("kova_llvm_bridge_canonical_layout_target(", source)
        for validator in ("annotations", "training"):
            call = f"tv_validate_pgo_{validator}(reference, profiled, PgoSchema."
            self.assertIn(call + "V1)", source)
            self.assertIn(call + "V2)", source)
            body = source.split(f"fn tv_validate_pgo_{validator}(", 1)[1].split("let ref_lines", 1)[0]
            self.assertNotIn("contains(profiled", body)


if __name__ == "__main__":
    unittest.main()
