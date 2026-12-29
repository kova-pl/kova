"""Standalone native verifier integration tests. No Python runtime dependency in the CLI."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
MODEL = HERE / "verify/lock.verify.json"
BROKEN = HERE / "broken.verify.json"
PREVIEW = Path("/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova")
KOVA = os.getenv("KOVA") or (PREVIEW if PREVIEW.exists() else shutil.which("kova"))
ENV = dict(os.environ, KOVA_STD_DIR=str(ROOT / "std"))


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def compile_kova(log, *args):
    with log.open("wb") as output:
        result = subprocess.run([KOVA, *args], cwd=ROOT, env=ENV, timeout=270,
                                stdout=output, stderr=subprocess.STDOUT)
    if result.returncode:
        raise AssertionError("\n".join(log.read_text(errors="replace").splitlines()[-80:]))


class SystemVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        folder = Path(cls.temp.name)
        cls.exe = folder / "kova-verify"
        cls.analysis = folder / "lock.analysis.json"
        compile_kova(folder / "build.log", "build", "tools/kova_verify", "-o", cls.exe)
        compile_kova(folder / "analysis.log", "check", f"--emit-analysis={cls.analysis}", HERE / "lock.kova")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.out = self.root / "nested dir" / "evidence"
        self.offline = dict(ENV, KOVA_TLC_JAR=str(self.root / "missing.jar"), PATH="")
        self.model = json.loads(MODEL.read_bytes())

    def invoke(self, *args, code=0, env=None):
        result = subprocess.run([self.exe, *args], cwd=self.root, env=env or self.offline,
                                capture_output=True, text=True, timeout=270)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def write(self, model):
        path = self.root / "local.verify.json"
        path.write_text(json.dumps(model), encoding="utf-8")
        return path

    def check(self, model, *flags, **kwargs):
        record = self.invoke("check", model, "--out", self.out, *flags, **kwargs)
        self.assertEqual(record, json.loads((self.out / "receipt.json").read_bytes()))
        self.assertEqual(record["schema"], "kova.system.receipt.v1")
        return record

    def test_emit_is_deterministic_without_java(self):
        first = self.check(HERE, "--emit-only")
        self.assertEqual(first["evidence_level"], "EMITTED_ONLY")
        self.assertIsNone(first["distinct_states"])
        self.assertEqual(first["input_sha256"], digest(MODEL))
        self.assertEqual(first["manifest_sha256"], digest(self.out / "manifest.json"))
        self.assertEqual(first["model_sha256"], digest(self.out / "System.tla"))
        self.assertEqual(first["config_sha256"], digest(self.out / "System.cfg"))
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(set(manifest["sha256"]), {"System.tla", "System.cfg", "C_BobOwns.cfg", "sourcemap.json"})
        for name, checksum in manifest["sha256"].items():
            self.assertEqual(checksum, digest(self.out / name))
            self.assertNotIn(b"\r", (self.out / name).read_bytes())
        tla = (self.out / "System.tla").read_text()
        self.assertTrue(tla.startswith("---- MODULE System ----\n"))
        self.assertTrue(tla.endswith("\n====\n"))
        for term in ("UNCHANGED v_bob", "v_alice' = TRUE", "WF_vars(A_Release)", "[][Next]_vars"):
            self.assertIn(term, tla)
        self.assertEqual((self.out / "System.cfg").read_text(),
                         "SPECIFICATION Spec\nCHECK_DEADLOCK TRUE\nINVARIANT TypeOK\n"
                         "INVARIANT I_Exclusive\nPROPERTY L_FreeAgain\n")
        self.assertEqual(first, self.check(MODEL.parent, "--emit-only"))
        self.assertEqual(first, self.check(MODEL, "--emit-only"))

    def test_source_from_compiler_analysis(self):
        rule = self.model["actions"][0]
        expected = rule.pop("source")
        rule["symbol"] = "bounded_lock.TakeAlice"
        descriptor = self.write(self.model)
        record = self.check(descriptor, "--emit-only", "--analysis", self.analysis)
        self.assertEqual(record["analysis_sha256"], digest(self.analysis))
        mapping = json.loads((self.out / "sourcemap.json").read_bytes())
        self.assertEqual(mapping["operators"]["A_TakeAlice"], expected)
        embedded = json.loads(self.analysis.read_bytes())
        embedded["system_model"] = self.model
        self.check(self.write(embedded), "--emit-only")
        self.assertEqual(mapping, json.loads((self.out / "sourcemap.json").read_bytes()))
        self.assertEqual(self.invoke("validate", self.write(self.model), code=2)["code"], "SV_MODEL")

    def test_domains_and_rejections(self):
        self.model["variables"].update(owner=["Idle", "Busy"], count=[0, 1])
        self.model["init"].update(owner="Idle", count=0)
        self.check(self.write(self.model), "--emit-only")
        tla = (self.out / "System.tla").read_text()
        self.assertIn('v_owner \\in {"Idle", "Busy"}', tla)
        self.assertIn("v_count \\in {0, 1}", tla)
        for change in ({"init": {"owner": "Absent"}}, {"init": {"alice": 1}},
                       {"init": {"missing": False}}, {"deadlock": "false"}, {"actions": []},
                       {"invarants": []}, {"variables": {"x": []}}, {"name": "x\n===="}):
            with self.subTest(change=change):
                path = self.write({**self.model, **change})
                self.assertEqual(self.invoke("validate", path, code=2)["code"], "SV_MODEL")
        self.model["actions"][0]["set"]["count"] = 2
        self.invoke("validate", self.write(self.model), code=2)
        self.invoke("check", MODEL, "--workers", "0", code=2)
        self.invoke("check", MODEL, "--timeout-ms", "abc", code=2)

    def test_freshness_and_unavailable(self):
        probe = self.invoke("doctor", code=3)
        self.assertEqual(probe["status"], "UNAVAILABLE")
        self.assertIn("KOVA_TLC_JAR", probe["message"])
        missing = self.check(MODEL, code=3)
        self.assertEqual(missing["evidence_level"], "UNAVAILABLE")
        self.assertEqual(missing["tlc_version"], "")
        first = self.check(MODEL, "--emit-only")
        keys = {missing["cache_key"], first["cache_key"]}
        adjusted = self.check(MODEL, "--emit-only", "--workers", "2")
        keys.add(adjusted["cache_key"])
        self.model["deadlock"] = False
        changed = self.check(self.write(self.model), "--emit-only")
        self.assertNotEqual(first["config_sha256"], changed["config_sha256"])
        keys.add(changed["cache_key"])
        self.model["actions"][0]["source"]["col"] = 4
        remapped = self.check(self.write(self.model), "--emit-only")
        self.assertEqual(remapped["model_sha256"], changed["model_sha256"])
        keys.add(remapped["cache_key"])
        keys.add(self.check(BROKEN, "--emit-only")["cache_key"])
        self.assertEqual(len(keys), 6)
        self.invoke("check", self.write({}), "--out", self.out, code=2)
        self.assertFalse((self.out / "receipt.json").exists())

    def test_replay_real_traces(self):
        self.check(BROKEN, "--emit-only")
        mapping = self.out / "sourcemap.json"
        inv = self.invoke("diagnose", HERE / "invariant.txt", mapping)
        self.assertEqual(inv["kind"], "INVARIANT")
        self.assertEqual(inv["operator"], "I_Exclusive")
        self.assertEqual(inv["source"], {"file": "lock.kova", "line": 23, "col": 1})
        self.assertEqual([s["action"] for s in inv["states"]], ["Init", "A_TakeAlice", "A_TakeBob"])
        self.assertEqual(inv["states"][2]["source"]["line"], 14)
        self.assertEqual(inv["states"][2]["values"], {"v_alice": "TRUE", "v_bob": "TRUE"})
        deadlock = self.invoke("diagnose", HERE / "deadlock.txt", mapping)
        self.assertEqual(deadlock["kind"], "DEADLOCK")
        self.assertEqual(deadlock["source"], {"file": "lock.kova", "line": 9, "col": 1})
        self.assertEqual(len(deadlock["states"]), 2)
        self.invoke("diagnose", MODEL, mapping, code=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
