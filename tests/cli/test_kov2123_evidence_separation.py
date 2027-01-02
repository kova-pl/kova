"""The solver and the scope of a framework check are separate decisions."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("z3") or os.environ.get("Z3_BIN"), "z3 not installed in environment")
class EvidenceTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.source = Path(work.name) / "model.kova"
        self.source.write_text("package model\n@ensures(r => r == x)\npub fn identity(x: i32) -> i32 { return x }\n")
        self.obs = self.source.with_suffix(".json")
        self.receipt = self.source.with_suffix(".receipt")
        self.base = dict(model="cursor", version="2", premises="pinned", definitions="live iff pinned",
                         rule="cursor.kova:12", rule_version="cursor@2", target="identity",
                         source_digest=hashlib.sha256(self.source.read_bytes()).hexdigest(),
                         checked=1, units=1, hits=2, sites=2, outcome="conforms")
        self.args = ["verify", "--framework-evidence", self.obs, "--framework-gate",
                     "--emit-receipt", self.receipt, self.source]

    def invoke(self, *args, code=0):
        result = subprocess.run([os.environ["KOVA_BIN"], *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, code, (result.stderr + result.stdout)[:600])
        return result.stdout

    def test_states(self):
        for state, changes in {
            "Unhit": dict(hits=0), "ZeroTarget": dict(target="missing"),
            "Disabled": dict(outcome="disabled"), "Partial": dict(hits=1, uncovered="a:3"),
            "Timeout": dict(outcome="timeout"), "ForgedSuccess": dict(signed_level="PROVED"),
            "Deactivated": dict(outcome="deactivated"), "WithPremises": {},
            "ContradictoryPremises": dict(contradictory=True), "Stale": dict(source_digest="old"),
            "Refuted": dict(outcome="refuted", counterexample="close twice"),
        }.items():
            with self.subTest(state=state):
                self.obs.write_text(json.dumps(self.base | changes))
                ok = state == "WithPremises"
                text = self.invoke(*self.args, code=0 if ok else 1)
                receipt = json.loads(self.receipt.read_text(encoding="utf-8", errors="replace"))
                self.assertEqual(receipt["evidence_state"], state)
                self.assertEqual(receipt["framework_gate_passed"], ok)
                self.assertIn("not_universal_proof", text)
                self.assertIn(state, text)
                view = json.loads(self.invoke("query", "--framework-receipt", self.receipt, "--json"))
                for key in ("framework_model", "implementation", "caller_coverage"):
                    self.assertIn(key, text)
                    self.assertEqual(view[key], receipt[key])
                self.assertEqual(view["evidence_state"], state)
                self.assertEqual(view["framework_model"]["version"], "2")
                self.assertNotIn("PROVED", json.dumps(view))

    def test_tamper_and_missing_gate(self):
        self.obs.write_text(json.dumps(self.base))
        report = json.loads(self.invoke(*self.args, "--json"))
        self.assertEqual(report["evidence_state"], "WithPremises")
        receipt = json.loads(self.receipt.read_text(encoding="utf-8", errors="replace"))
        receipt["caller_coverage"]["hit_callsites"] = 0
        self.receipt.write_text(json.dumps(receipt))
        self.invoke("query", "--framework-receipt", self.receipt, "--json", code=2)
        self.invoke("verify", "--framework-gate", self.source, code=1)


if __name__ == "__main__":
    unittest.main()
