# verify_cmd: python3 -B tests/verify/sys_verify_tlc/test_sys_verify.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && git diff --check
"""Standalone native verifier integration tests. No Python runtime dependency in the CLI."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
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
        self.assertEqual(set(manifest["sha256"]), {"System.tla", "System.cfg", "C_0.cfg", "sourcemap.json"})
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
        (self.root / "verify").mkdir()
        shutil.copyfile(MODEL, self.root / "verify/default.verify.json")
        self.assertEqual(first, self.invoke("check", "--emit-only"))
        self.assertTrue((self.root / "verify-out/receipt.json").exists())

    def test_cover_filenames_are_unique_under_case_folding(self):
        goal = self.model["cover"][0]
        self.model["cover"] = [dict(goal, name="Ready"), dict(goal, name="ready", predicate={"alice": True})]
        descriptor = self.write(self.model)
        first = self.check(descriptor, "--emit-only")
        hashes = json.loads((self.out / "manifest.json").read_bytes())["sha256"]
        self.assertEqual(len(hashes), len({name.casefold() for name in hashes}))
        for index, operator in enumerate(("C_Ready", "C_ready")):
            name = f"C_{index}.cfg"
            self.assertEqual(hashes[name], digest(self.out / name))
            self.assertIn(f"INVARIANT {operator}\n", (self.out / name).read_text())
        self.assertEqual(first, self.check(descriptor, "--emit-only"))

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
        for message in ("Temporal properties were violated.", "Temporal property L_FreeAgain was violated."):
            log = self.root / "liveness.log"
            log.write_text(f"Error: {message}\nState 1: <Initial predicate>\nState 2: Stuttering\n")
            temporal = self.invoke("diagnose", log, mapping)
            self.assertEqual(temporal["operator"], "L_FreeAgain")
            self.assertEqual(temporal["source"]["line"], 20)
            self.assertEqual(temporal["states"][-1]["action"], "Stuttering")

    def test_deadlock_after_stop_stuttering(self):
        action = self.model["actions"][0]
        action["name"] = "StopStuttering"
        self.check(self.write(self.model), "--emit-only")
        log = self.root / "deadlock.log"
        log.write_text((HERE / "deadlock.txt").read_text().replace("A_TakeAlice", "A_StopStuttering"))
        diag = self.invoke("diagnose", log, self.out / "sourcemap.json")
        self.assertEqual(diag["kind"], "DEADLOCK")
        self.assertEqual(diag["states"][-1]["action"], "A_StopStuttering")
        self.assertEqual(diag["states"][-1]["source"], action["source"])
        self.assertEqual(diag["operator"], "A_StopStuttering")
        self.assertEqual(diag["source"], action["source"])

    def stub_tlc(self):
        java = self.root / "java"
        java.write_text("""#!/bin/sh
case "$*" in
    *tla2sany.SANY*) echo 'Semantic processing of module System'; exit 0 ;;
esac
echo 'TLC2 Version stub'
case "$*" in
    *System.cfg*)
        if [ "$STAGE" = cover ]; then
            echo 'Model checking completed. No error has been found.'
            echo '5 states generated, 3 distinct states found, 0 states left on queue.'
            exit 0
        fi ;;
esac
echo "Error: $VIOLATION"
case "$STATUS" in
    137) kill -KILL "$$" ;;
    143) kill -TERM "$$" ;;
    *) exit "$STATUS" ;;
esac
""")
        java.chmod(0o755)
        return dict(ENV, KOVA_TLC_JAR=str(java), PATH=str(self.root))

    def test_tlc_exit_must_match_violation(self):
        stub = self.stub_tlc()
        cases = (("main", "Invariant I_Exclusive is violated.", 12),
                 ("main", "Deadlock reached.", 11),
                 ("main", "Temporal property L_FreeAgain was violated.", 13),
                 ("cover", "Invariant C_BobOwns is violated.", 12))
        for stage, violation, expected in cases:
            for status in (0, 10, 11, 12, 13, 14, 42, 137, 143):
                with self.subTest(stage=stage, violation=violation, status=status):
                    env = dict(stub, STAGE=stage, VIOLATION=violation, STATUS=str(status))
                    if status != expected:
                        result = self.check(MODEL, env=env, code=3)
                        self.assertEqual(result["evidence_level"], "TOOL_ERROR")
                        self.assertEqual(result["cover"], {})
                        self.assertNotIn("diagnostic", result)
                    elif stage == "main":
                        result = self.check(MODEL, env=env, code=1)
                        self.assertEqual(result["evidence_level"], "COUNTEREXAMPLE")
                    else:
                        result = self.check(MODEL, env=env)
                        self.assertEqual(result["cover"], {"C_BobOwns": True})

    def test_cover_requires_its_own_invariant(self):
        env = dict(self.stub_tlc(), STAGE="cover", STATUS="12", VIOLATION="Invariant C_Other is violated.")
        result = self.check(MODEL, env=env, code=3)
        self.assertEqual(result["evidence_level"], "TOOL_ERROR")
        self.assertEqual(result["cover"], {})
        env["VIOLATION"] = "Invariant C_BobOwns is violated by the initial state:"
        self.assertEqual(self.check(MODEL, env=env)["cover"], {"C_BobOwns": True})

    def test_state_machine_hir_to_smir_and_tla(self):
        smir_path = self.root / "conn.smir.json"
        env = dict(ENV, KOVA_SMIR_OUT=str(smir_path))
        proc = subprocess.run([KOVA, "check", HERE / "conn_sm.kova"], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        smir = json.loads(smir_path.read_bytes())
        self.assertEqual(smir["schema"], "kova.smir.state_machine.v1")
        self.assertEqual(len(smir["machines"]), 1)
        self.assertEqual(smir["machines"][0]["struct"], "Connection")

        lowered_path = self.root / "conn.verify.json"
        res = self.invoke("lower-smir", smir_path, "--source-file", "conn_sm.kova", "--out", lowered_path)
        self.assertEqual(res["schema"], "kova.system.v1")
        descriptor = json.loads(lowered_path.read_bytes())
        self.assertEqual(descriptor["name"], "Connection")
        self.assertEqual(descriptor["variables"], {"state": ["Init", "Connected", "Authed", "Closed"]})
        self.assertEqual(descriptor["init"], {"state": "Init"})
        self.assertFalse(descriptor["deadlock"])
        self.assertEqual(len(descriptor["actions"]), 4)
        self.assertEqual(descriptor["cover"][0]["name"], "Reach_Closed")

        first = self.check(smir_path, "--source-file", "conn_sm.kova", "--emit-only")
        second = self.check(smir_path, "--source-file", "conn_sm.kova", "--emit-only")
        self.assertEqual(first, second)
        self.assertEqual(first["model"], "Connection")
        self.assertEqual(first["input_sha256"], digest(smir_path))
        tla_bytes = (self.out / "System.tla").read_bytes()
        self.assertNotIn(b"\r", tla_bytes)
        tla = tla_bytes.decode("utf-8")
        for term in (
            'v_state \\in {"Init", "Connected", "Authed", "Closed"}',
            'Init == TypeOK /\\ (v_state = "Init")',
            "A_Step_Init_to_Connected ==",
            "A_Step_Authed_to_Closed ==",
            'C_Reach_Closed == ~(v_state = "Closed")',
        ):
            self.assertIn(term, tla)
        self.assertEqual((self.out / "System.cfg").read_text(),
                         "SPECIFICATION Spec\nCHECK_DEADLOCK FALSE\nINVARIANT TypeOK\nINVARIANT I_ValidState\n")

        # Multi-machine SMIR requires --machine; explicit --machine selects cleanly.
        m2 = dict(smir["machines"][0], struct="SecondConn", field="phase")
        multi_path = self.root / "multi.smir.json"
        multi_path.write_text(json.dumps({"schema": "kova.smir.state_machine.v1",
                                          "machines": [smir["machines"][0], m2]}), encoding="utf-8")
        self.assertEqual(self.invoke("lower-smir", multi_path, code=2)["code"], "SV_MODEL")
        self.assertEqual(self.invoke("validate", multi_path, "--machine", "SecondConn")["model"], "SecondConn")
        self.assertEqual(self.invoke("validate", multi_path, "--machine", "Missing", code=2)["code"], "SV_MODEL")

        # Invalid SMIR documents are rejected cleanly.
        for bad in (
            dict(smir["machines"][0], transitions=[]),
            dict(smir["machines"][0], initial="Ghost"),
            dict(smir["machines"][0], terminal=["Ghost"]),
            dict(smir["machines"][0], transitions=[{"from": "Init", "to": "Connected"}, {"from": "Init", "to": "Connected"}]),
        ):
            with self.subTest(bad=bad):
                p = self.root / "bad.smir.json"
                p.write_text(json.dumps({"schema": "kova.smir.state_machine.v1", "machines": [bad]}), encoding="utf-8")
                self.assertEqual(self.invoke("lower-smir", p, code=2)["code"], "SV_MODEL")

    def test_sim_repro_offline_and_compiles(self):
        self.check(BROKEN, "--emit-only")
        mapping = self.out / "sourcemap.json"
        repro_path = self.root / "repro_inv.kova"
        summary = self.invoke("sim-repro", HERE / "invariant.txt", mapping,
                              "--model", "BrokenLock", "--out", repro_path)
        self.assertEqual(summary["schema"], "kova.sim.repro.receipt.v1")
        raw = repro_path.read_bytes()
        self.assertNotIn(b"\r", raw)
        text = raw.decode("utf-8")
        for needle in (
            'pub const VIOLATION_KIND: String = "INVARIANT"',
            'pub const VIOLATED_OPERATOR: String = "I_Exclusive"',
            'pub const VIOLATION_SOURCE: String = "lock.kova:23:1"',
            "SimUniverse.new(",
            "DecisionLog.new()",
            'action: "A_TakeAlice"',
            'action: "A_TakeBob"',
            'state_summary: "v_alice=TRUE, v_bob=TRUE"',
        ):
            self.assertIn(needle, text)

        run = subprocess.run([KOVA, "run", repro_path], cwd=ROOT, env=ENV,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
        self.assertIn("sim-repro confirmed: model=BrokenLock kind=INVARIANT operator=I_Exclusive steps=3 source=lock.kova:23:1",
                      run.stdout)

        # Deadlock + liveness cycle traces also generate valid deterministic skeletons.
        dl_path = self.root / "repro_dl.kova"
        self.invoke("sim-repro", HERE / "deadlock.txt", mapping, "--model", "BoundedLock", "--out", dl_path)
        dl_text = dl_path.read_text(encoding="utf-8")
        self.assertIn('pub const VIOLATION_KIND: String = "DEADLOCK"', dl_text)
        self.assertIn('action: "A_TakeAlice"', dl_text)

        live_log = self.root / "liveness_cycle.log"
        live_log.write_text(
            "Error: Temporal property L_FreeAgain was violated.\n"
            "State 1: <Initial predicate>\n/\\ v_alice = FALSE\n/\\ v_bob = FALSE\n"
            "State 2: <A_TakeAlice line 10, col 5 to line 12, col 22 of module System>\n/\\ v_alice = TRUE\n/\\ v_bob = FALSE\n"
            "Back to state 2\n",
            encoding="utf-8",
        )
        live_repro = self.root / "repro_live.kova"
        self.invoke("sim-repro", live_log, mapping, "--model", "BoundedLock", "--out", live_repro)
        live_text = live_repro.read_text(encoding="utf-8")
        self.assertIn('pub const VIOLATION_KIND: String = "LIVENESS"', live_text)
        self.assertIn('pub const VIOLATED_OPERATOR: String = "L_FreeAgain"', live_text)
        self.assertIn("pub const BACK_TO_STATE: i64 = 2", live_text)

        # check --emit-sim-repro emits repro only on COUNTEREXAMPLE and hashes it in receipt.json.
        emitted_repro = self.root / "should_not_exist.kova"
        self.check(MODEL, "--emit-only", "--emit-sim-repro", emitted_repro)
        self.assertFalse(emitted_repro.exists())

        stub_repro = self.root / "stub_repro.kova"
        env = dict(self.stub_tlc(), STAGE="main", STATUS="12", VIOLATION="Invariant I_Exclusive is violated.")
        rec = self.check(MODEL, "--emit-sim-repro", stub_repro, env=env, code=1)
        self.assertTrue(stub_repro.exists())
        self.assertEqual(rec["sim_repro_path"], str(stub_repro))
        self.assertEqual(rec["sim_repro_sha256"], digest(stub_repro))

    def test_live_tlc(self):
        env = ENV.copy()
        # The runner searches the working directory as well as install paths.
        if (ROOT / "tla2tools.jar").exists() and not env.get("TLC_JAR"):
            env.setdefault("KOVA_TLC_JAR", str(ROOT / "tla2tools.jar"))
        probe = subprocess.run([self.exe, "doctor"], cwd=self.root, env=env,
                               capture_output=True, text=True, timeout=270)
        info = json.loads(probe.stdout)
        if info["status"] == "UNAVAILABLE" and not (env.get("KOVA_TLC_JAR") or env.get("TLC_JAR")):
            self.assertEqual(probe.returncode, 3)
            self.skipTest(json.dumps({"status": "SKIP", "backend": "TLC", "reason": info["message"]}))
        self.assertEqual(probe.returncode, 0, info)
        self.assertEqual(info["status"], "AVAILABLE")
        self.assertIn("TLC2 Version", info["tlc_version"])
        live = self.check(MODEL, "--workers", "2", env=env)
        self.assertEqual(live["evidence_level"], "FINITE_MODEL_CHECKED")
        self.assertEqual(live["tlc_version"], info["tlc_version"])
        self.assertEqual(live["distinct_states"], 3)
        self.assertEqual(live["states_generated"], 5)
        self.assertEqual(live["cover"], {"C_BobOwns": True})
        self.assertEqual(live["log_sha256"], digest(self.out / "tlc.log"))
        self.assertFalse((self.out / "states").exists())

        mutant = self.check(BROKEN, env=env, code=1)
        self.assertEqual(mutant["evidence_level"], "COUNTEREXAMPLE")
        diag = self.out / "diagnostics.json"
        self.assertEqual(mutant["diagnostics_sha256"], digest(diag))
        self.assertEqual(mutant["diagnostic"], json.loads(diag.read_bytes()))
        self.assertEqual(mutant["diagnostic"]["operator"], "I_Exclusive")
        self.assertEqual(mutant["diagnostic"]["states"][-1]["source"]["line"], 14)
        self.assertNotEqual(mutant["cache_key"], live["cache_key"])

        self.model["actions"][-1]["fair"] = False
        unfair = self.check(self.write(self.model), env=env, code=1)
        self.assertEqual(unfair["diagnostic"]["kind"], "LIVENESS")
        self.assertEqual(unfair["diagnostic"]["operator"], "L_FreeAgain")
        self.model.pop("liveness")
        self.model["actions"].pop()
        stuck = self.check(self.write(self.model), env=env, code=1)
        self.assertEqual(stuck["diagnostic"]["kind"], "DEADLOCK")
        self.model["deadlock"] = False
        self.model["variables"].update(phase=["Ready", "Done"], count=[0, 1])
        self.model["init"].update(phase="Ready", count=0)
        goal = self.model["cover"][0]
        self.model["cover"] = [dict(goal, name="Ready", predicate={"phase": "Ready"}),
                               dict(goal, name="ready", predicate={"phase": "Done"})]
        allowed = self.check(self.write(self.model), env=env)
        self.assertEqual(allowed["evidence_level"], "FINITE_MODEL_CHECKED")
        self.assertEqual(allowed["cover"], {"C_Ready": True, "C_ready": False})
        self.assertFalse(diag.exists())

        self.model["init"] = False
        empty = self.check(self.write(self.model), env=env, code=3)
        self.assertEqual(empty["evidence_level"], "TOOL_ERROR")
        timed = self.check(MODEL, "--timeout-ms", "1", env=env, code=3)
        self.assertEqual(timed["evidence_level"], "TIMEOUT")
        flag = self.root / "cancel"
        with subprocess.Popen([self.exe, "check", MODEL, "--out", self.out, "--cancel-file", flag],
                              cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as task:
            time.sleep(0.1)
            flag.touch()
            stdout, stderr = task.communicate(timeout=270)
            self.assertEqual(task.returncode, 3, (stdout, stderr))
            self.assertEqual(json.loads(stdout)["evidence_level"], "CANCELLED")
        self.assertFalse((self.out / "tlc.log").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
