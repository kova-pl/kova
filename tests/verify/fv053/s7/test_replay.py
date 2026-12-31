"""Run against the native verifier built from this checkout."""
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch
import shutil
import subprocess
import sys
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

    def test_identity_changes_only_on_rebuild(self):
        folder = self.out / "tools/kova_verify"
        shutil.copytree(HERE.parents[3] / "tools/kova_verify", folder)
        original = HERE / "broken.json"
        edited = self.out / "edited.json"
        rebuilt = self.out / "kova-verify"
        sources = [folder / name for name in ("broken_lock.kova", "sim_sut_adapter.kova")]
        for source in sources:
            before = source.read_bytes()
            source.write_bytes(before + b"\n// changed after compilation\n")
            mapping = json.loads(original.read_bytes())
            hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in sources]
            identity = ":".join([*hashes, mapping["adapter"]])
            mapping["implementation_digest"] = hashlib.sha256(identity.encode()).hexdigest()
            edited.write_text(json.dumps(mapping))
            with patch.dict(os.environ, KOVA_SOURCE_ROOT=str(self.out)):
                self.invoke("sim-replay", MODEL, LOG, original)
                self.invoke("sim-replay", MODEL, LOG, edited, code=2)
            subprocess.run([sys.executable, folder / "build.py", "-o", rebuilt],
                           check=True, timeout=270)
            source.write_bytes(before)
            with patch.dict(os.environ, KOVA_VERIFY_BIN=str(rebuilt)):
                self.invoke("sim-replay", MODEL, LOG, original, code=2)
                self.invoke("sim-replay", MODEL, LOG, edited)

    def test_pair(self):
        for name, status, divergence in (("broken", "reproduced", None), ("fixed", "diverged", 2)):
            path = HERE / (name + ".json")
            mapping = json.loads(path.read_bytes())
            source = HERE.parents[3] / "tools/kova_verify/broken_lock.kova"
            hashes = [hashlib.sha256(f.read_bytes()).hexdigest()
                      for f in (source, source.with_name("sim_sut_adapter.kova"))]
            identity = ":".join([*hashes, mapping["adapter"]])
            self.assertEqual(hashlib.sha256(identity.encode()).hexdigest(), mapping["implementation_digest"])
            r = self.invoke("sim-replay", MODEL, LOG, path)
            self.assertEqual(r["status"], status)
            self.assertTrue(r["deterministic"])
            self.assertEqual(r["first_divergence"], divergence)
            self.assertEqual(r["property_violation_observed"], divergence is None)
            self.assertEqual(r["states_checked"], 3 if divergence is None else 2)
            self.assertEqual(r, self.invoke("sim-replay", MODEL, LOG, path))

    def test_bound_stutter_requires_weak_fairness(self):
        log = self.out / "trace"
        log.write_text(LOG.read_text().replace("Invariant I_Exclusive is violated",
                                               "Temporal property L_FreeAgain was violated")
                       + "\nBack to state 3\n")
        model = self.out / "lock.json"
        path = self.out / "sut.json"
        evidence = self.out / "out"
        for fair, extra in ((True, False), (False, False), (False, True)):
            descriptor = json.loads(MODEL.read_bytes())
            descriptor["actions"][-1]["fair"] = fair
            if extra:
                descriptor["actions"].append(dict(descriptor["actions"][-1], name="Wake", fair=True))
            model.write_text(json.dumps(descriptor))
            self.invoke("check", model, "--emit-only", "--out", evidence)
            binding = json.loads((evidence / "binding.json").read_bytes())
            diagnostic = self.invoke("diagnose", log, evidence / "sourcemap.json")
            encoded = json.dumps(diagnostic, separators=(",", ":")).encode()
            mapping = json.loads((HERE / "broken.json").read_bytes())
            mapping["model_sha256"] = binding["model_sha256"]
            mapping["sourcemap_sha256"] = hashlib.sha256((evidence / "sourcemap.json").read_bytes()).hexdigest()
            mapping["properties"]["L_FreeAgain"] = "free_again"
            mapping["cycle"] = dict(close_action="Stuttering", method="stutter",
                                    fairness_digest=binding["fairness_digest"],
                                    diagnostic_sha256=hashlib.sha256(encoded).hexdigest())
            path.write_text(json.dumps(mapping))
            r = self.invoke("sim-replay", model, log, path)
            if extra:
                self.assertFalse(r["fairness_checked"])
                self.assertEqual(r["status"], "inconclusive_liveness_replay")
                continue
            self.assertTrue(r["cycle_closed"] and r["fairness_checked"], r)
            self.assertEqual(r["transitions_executed"], 3)
            # Release stays enabled but never runs on the stuttering loop.
            self.assertEqual(r["status"], "inconclusive_liveness_replay" if fair else "reproduced")
            del mapping["cycle"]["fairness_digest"]
            path.write_text(json.dumps(mapping))
            incomplete = self.invoke("sim-replay", model, log, path)
            self.assertEqual(incomplete["status"], "inconclusive_liveness_replay")

    def test_missing_or_incompatible_invariant(self):
        model = self.out / "model.json"
        path = self.out / "map.json"
        evidence = self.out / "evidence"
        for name in ("Other", "Exclusive"):
            descriptor = json.loads(MODEL.read_bytes())
            descriptor["invariants"][0].update(name=name, predicate={"alice": True})
            model.write_text(json.dumps(descriptor))
            self.invoke("check", model, "--emit-only", "--out", evidence)
            mapping = json.loads((HERE / "broken.json").read_bytes())
            mapping["model_sha256"] = json.loads((evidence / "binding.json").read_bytes())["model_sha256"]
            mapping["sourcemap_sha256"] = hashlib.sha256((evidence / "sourcemap.json").read_bytes()).hexdigest()
            path.write_text(json.dumps(mapping))
            self.assertEqual(self.invoke("sim-replay", model, LOG, path, code=2)["code"], "SV_REPLAY")

    def test_reject_semantic_extensions(self):
        machine = dict(struct="Lock", field="state", initial="Free", states=["Free", "Held"],
                       transitions=[{"from": "Free", "to": "Held"}])
        path = self.out / "smir.json"
        for bad in (dict(machine, schema="kova.smir.state_machine.v2"), dict(machine, actions=[]),
                    dict(machine, transitions=[dict(machine["transitions"][0], guard=False)]),
                    dict(machine, transitions=[dict(machine["transitions"][0], action="take")]),
                    dict(schema="kova.smir.state_machine.v1", machines=[machine], fairness=True)):
            path.write_text(json.dumps(bad))
            self.invoke("validate", path, code=2)
            self.invoke("lower-smir", path, code=2)

    def test_protect_analysis(self):
        original = b'{"schema":"keel.analysis.v1"}'
        for name in ("binding.json", "receipt.json", "smir.json", "evidence.json", "analysis.json"):
            path = self.out / name
            path.write_bytes(original)
            extra = ["--emit-sim-repro", path] if name == "analysis.json" else []
            error = self.invoke("check", MODEL, "--out", self.out, "--analysis", path,
                                "--emit-only", *extra, code=2)
            self.assertEqual(error["code"], "SV_OUTPUT")
            self.assertEqual(path.read_bytes(), original)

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
