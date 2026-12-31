"""Run against the native verifier built from this checkout."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
TLC = HERE.parents[1] / "sys_verify_tlc"
MODEL = TLC / "broken.verify.json"
LOG = TLC / "invariant.txt"


class Replay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)

    def invoke(self, *args, code=0):
        p = subprocess.run([os.environ["KOVA_VERIFY_BIN"], *args], capture_output=True,
                           timeout=270, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_pair(self):
        for name, status, divergence in (("broken", "reproduced", None), ("fixed", "diverged", 2)):
            path = HERE / (name + ".json")
            mapping = json.loads(path.read_bytes())
            source = HERE.parents[3] / "tools/kova_verify/broken_lock.kova"
            identity = hashlib.sha256(source.read_bytes()).hexdigest() + ":" + mapping["adapter"]
            self.assertEqual(hashlib.sha256(identity.encode()).hexdigest(), mapping["implementation_digest"])
            r = self.invoke("sim-replay", MODEL, LOG, path)
            self.assertEqual(r["status"], status)
            self.assertTrue(r["deterministic"])
            self.assertEqual(r["first_divergence"], divergence)
            self.assertEqual(r["property_violation_observed"], divergence is None)
            self.assertEqual(r["states_checked"], 3 if divergence is None else 2)
            self.assertEqual(r, self.invoke("sim-replay", MODEL, LOG, path))

    def test_protect_mapping(self):
        original = (HERE / "broken.json").read_bytes()
        for name in ("binding.json", "evidence.json", "replay.json", "receipt.json"):
            path = self.out / name
            path.write_bytes(original)
            self.invoke("check", MODEL, "--out", self.out, "--sut-map", path, "--emit-only", code=2)
            self.assertEqual(path.read_bytes(), original)
        path = self.out / "user-map.json"
        path.write_bytes(original)
        self.invoke("check", MODEL, "--out", self.out, "--sut-map", path, "--emit-sim-repro", path, code=2)
        self.assertEqual(path.read_bytes(), original)

    def test_liveness_and_mutants(self):
        log = self.out / "trace"
        text = LOG.read_text()
        log.write_text(text.replace("Invariant I_Exclusive is violated", "Temporal property L_FreeAgain was violated")
                       + "\nBack to state 2\n")
        r = self.invoke("sim-replay", MODEL, log, HERE / "broken.json")
        self.assertEqual(r["status"], "inconclusive_liveness_replay")
        self.assertFalse(r["property_violation_observed"])
        log.write_text(text.replace("State 3:", "State 2:"))
        self.invoke("sim-replay", MODEL, log, HERE / "broken.json", code=2)
        log.write_text(text.replace("v_bob = TRUE", "v_bob = FALSE"))
        self.assertEqual(self.invoke("sim-replay", MODEL, log, HERE / "broken.json")["status"], "diverged")
        for key in ("model_sha256", "sourcemap_sha256", "implementation_digest", "adapter"):
            mapping = json.loads((HERE / "broken.json").read_bytes())
            mapping[key] += "x"
            log.write_text(json.dumps(mapping))
            self.invoke("sim-replay", MODEL, LOG, log, code=2)

    @unittest.skipUnless(os.getenv("KOVA_TLC_JAR"), "TLC jar required")
    def test_live_graph(self):
        self.invoke("check", MODEL, "--out", self.out, "--sut-map", HERE / "broken.json", code=1)
        graph = json.loads((self.out / "evidence.json").read_bytes())
        replay = json.loads((self.out / "replay.json").read_bytes())
        binding = json.loads((self.out / "binding.json").read_bytes())
        self.assertEqual(binding["tlc_jar_sha256"], hashlib.sha256(Path(os.environ["KOVA_TLC_JAR"]).read_bytes()).hexdigest())
        self.assertEqual(binding["diagnostic_digest"], replay["diagnostic_digest"])
        self.assertEqual(graph["edges"][0]["mapping_digest"], replay["refinement_map_digest"])
        self.assertEqual({n["status"] for n in graph["nodes"]}, {"Reproduced", "Refuted"})


if __name__ == "__main__":
    unittest.main()
