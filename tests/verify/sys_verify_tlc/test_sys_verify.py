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

    def test_compiler_graph_vector(self):
        self.check(BROKEN, "--emit-only")
        binding = json.loads((self.out / "binding.json").read_bytes())
        self.assertEqual(binding["sourcemap_sha256"], digest(self.out / "sourcemap.json"))
        self.assertEqual(binding["input_sha256"], digest(BROKEN))
        self.assertEqual((self.out / "evidence.json").read_bytes(),
                         (HERE.parent / "fv053/s7/tlc_graph.json").read_bytes())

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

        # Legacy spanless SMIR fixture (explicitly stripped) must produce null (never fabricated 1:1).
        legacy_smir = json.loads(smir_path.read_bytes())
        legacy_smir["machines"][0].pop("source", None)
        legacy_smir_path = self.root / "conn_legacy.smir.json"
        legacy_smir_path.write_text(json.dumps(legacy_smir), encoding="utf-8")
        lowered_unmapped_path = self.root / "conn_unmapped.verify.json"
        res_unmapped = self.invoke("lower-smir", legacy_smir_path, "--out", lowered_unmapped_path)
        self.assertEqual(res_unmapped["schema"], "kova.system.v1")
        unmapped_desc = json.loads(lowered_unmapped_path.read_bytes())
        self.assertIsNone(unmapped_desc["actions"][0]["source"])
        self.assertTrue(unmapped_desc["deadlock"])
        self.assertEqual([a["name"] for a in unmapped_desc["actions"]][-1], "Done_Closed")

        # When the compiler emits real source spans, verify they match the actual declaration.
        if smir["machines"][0].get("source") is not None:
            comp_src = smir["machines"][0]["source"]
            self.assertTrue(comp_src["file"].endswith("conn_sm.kova"), comp_src)
            self.assertEqual((comp_src["line"], comp_src["col"]), (10, 1))
            comp_lowered_path = self.root / "conn_comp.verify.json"
            self.invoke("lower-smir", smir_path, "--out", comp_lowered_path)
            comp_desc = json.loads(comp_lowered_path.read_bytes())
            self.assertEqual(comp_desc["actions"][0]["source"], comp_src)

        # SMIR carrying real source spans preserves exact file/line/col without fabrication.
        mapped_smir = json.loads(smir_path.read_bytes())
        mapped_smir["machines"][0]["source"] = {"file": "conn_sm.kova", "line": 10, "col": 1}
        mapped_smir_path = self.root / "conn_mapped.smir.json"
        mapped_smir_path.write_text(json.dumps(mapped_smir), encoding="utf-8")
        lowered_path = self.root / "conn.verify.json"
        res = self.invoke("lower-smir", mapped_smir_path, "--out", lowered_path)
        self.assertEqual(res["schema"], "kova.system.v1")
        descriptor = json.loads(lowered_path.read_bytes())
        self.assertEqual(descriptor["name"], "Connection")
        self.assertEqual(descriptor["variables"], {"state": ["Init", "Connected", "Authed", "Closed"]})
        self.assertEqual(descriptor["init"], {"state": "Init"})
        self.assertTrue(descriptor["deadlock"])
        self.assertEqual(len(descriptor["actions"]), 5)
        self.assertEqual(descriptor["actions"][0]["source"], {"file": "conn_sm.kova", "line": 10, "col": 1})
        self.assertEqual(descriptor["actions"][4]["name"], "Done_Closed")
        self.assertEqual(descriptor["cover"][0]["name"], "Reach_Closed")

        first = self.check(mapped_smir_path, "--publish-smir", "--emit-only")
        second = self.check(mapped_smir_path, "--publish-smir", "--emit-only")
        self.assertEqual(first, second)
        self.assertEqual(first["model"], "Connection")
        self.assertEqual(first["input_sha256"], digest(mapped_smir_path))
        published_smir = self.out / "smir.json"
        self.assertEqual(published_smir.read_bytes(), mapped_smir_path.read_bytes())

        # Re-running directly against <out>/smir.json without --publish-smir must preserve it.
        rechecked = self.check(published_smir, "--emit-only")
        self.assertEqual(rechecked["input_sha256"], digest(mapped_smir_path))
        self.assertEqual(published_smir.read_bytes(), mapped_smir_path.read_bytes())
        # --publish-smir targeting <out>/smir.json itself is rejected without deleting it.
        self.assertEqual(
            self.invoke("check", published_smir, "--out", self.out, "--publish-smir", "--emit-only",
                        code=2)["code"],
            "SV_OUTPUT",
        )
        self.assertTrue(published_smir.exists())
        tla_bytes = (self.out / "System.tla").read_bytes()
        self.assertNotIn(b"\r", tla_bytes)
        tla = tla_bytes.decode("utf-8")
        for term in (
            'v_state \\in {"Init", "Connected", "Authed", "Closed"}',
            'Init == TypeOK /\\ (v_state = "Init")',
            "A_Step_Init_to_Connected ==",
            "A_Step_Authed_to_Closed ==",
            "A_Done_Closed ==",
            'C_Reach_Closed == ~(v_state = "Closed")',
        ):
            self.assertIn(term, tla)
        self.assertEqual((self.out / "System.cfg").read_text(),
                         "SPECIFICATION Spec\nCHECK_DEADLOCK TRUE\nINVARIANT TypeOK\nINVARIANT I_ValidState\n")

        # Stale smir.json is retired on non-SMIR runs in the same output directory.
        self.check(MODEL, "--emit-only")
        self.assertFalse((self.out / "smir.json").exists())

        # Mixed terminal/nonterminal deadlock: only declared terminals receive self-loops.
        mixed = {
            "schema": "kova.smir.state_machine.v1",
            "machines": [{
                "struct": "Mixed",
                "field": "state",
                "enum": "MixedState",
                "states": ["Init", "Closed", "Stuck"],
                "initial": "Init",
                "terminal": ["Closed"],
                "transitions": [
                    {"from": "Init", "to": "Closed"},
                    {"from": "Init", "to": "Stuck"},
                ],
            }],
        }
        mixed_path = self.root / "mixed.smir.json"
        mixed_path.write_text(json.dumps(mixed), encoding="utf-8")
        self.check(mixed_path, "--emit-only")
        mixed_tla = (self.out / "System.tla").read_text()
        self.assertIn("CHECK_DEADLOCK TRUE\n", (self.out / "System.cfg").read_text())
        self.assertIn("A_Done_Closed ==", mixed_tla)
        self.assertNotIn("A_Done_Stuck", mixed_tla)
        mixed_smap = json.loads((self.out / "sourcemap.json").read_bytes())
        self.assertIsNone(mixed_smap["operators"]["A_Step_Init_to_Stuck"])

        # Multi-machine SMIR requires --machine; explicit --machine selects cleanly.
        m2 = dict(smir["machines"][0], struct="SecondConn", field="phase")
        multi_path = self.root / "multi.smir.json"
        multi_path.write_text(json.dumps({"schema": "kova.smir.state_machine.v1",
                                          "machines": [smir["machines"][0], m2]}), encoding="utf-8")
        self.assertEqual(self.invoke("lower-smir", multi_path, code=2)["code"], "SV_MODEL")
        self.assertEqual(self.invoke("validate", multi_path, "--machine", "SecondConn")["model"], "SecondConn")
        self.assertEqual(self.invoke("validate", multi_path, "--machine", "Missing", code=2)["code"], "SV_MODEL")

        # Invalid SMIR documents (including compiler E0294 terminal invariants) are rejected.
        for bad in (
            dict(smir["machines"][0], transitions=[]),
            dict(smir["machines"][0], initial="Ghost"),
            dict(smir["machines"][0], terminal=["Ghost"]),
            dict(smir["machines"][0], initial="Closed"),
            dict(smir["machines"][0], transitions=[{"from": "Closed", "to": "Init"}]),
            dict(smir["machines"][0], transitions=[{"from": "Init", "to": "Connected"}, {"from": "Init", "to": "Connected"}]),
        ):
            with self.subTest(bad=bad):
                p = self.root / "bad.smir.json"
                p.write_text(json.dumps({"schema": "kova.smir.state_machine.v1", "machines": [bad]}), encoding="utf-8")
                self.assertEqual(self.invoke("lower-smir", p, code=2)["code"], "SV_MODEL")

    def run_generated_repro(self, repro_path):
        run = subprocess.run([KOVA, "run", repro_path], cwd=ROOT, env=ENV,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
        self.assertIn("sim-repro skeleton trace validated (SUT hooks not wired):", run.stdout)
        self.assertNotIn("confirmed:", run.stdout)
        return run.stdout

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
            "Status: SKELETON_ONLY",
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
        inv_out = self.run_generated_repro(repro_path)
        self.assertIn("operator=I_Exclusive steps=3 source=lock.kova:23:1", inv_out)

        # Deadlock repro compiles and runs cleanly.
        dl_path = self.root / "repro_dl.kova"
        self.invoke("sim-repro", HERE / "deadlock.txt", mapping, "--model", "BoundedLock", "--out", dl_path)
        self.assertIn('pub const VIOLATION_KIND: String = "DEADLOCK"', dl_path.read_text(encoding="utf-8"))
        dl_out = self.run_generated_repro(dl_path)
        self.assertIn("kind=DEADLOCK", dl_out)

        # Liveness cycle repro compiles and runs cleanly; different cycle/action alters transcript_hash.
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
        self.assertIn("pub const BACK_TO_STATE: i64 = 2", live_repro.read_text(encoding="utf-8"))
        live_out = self.run_generated_repro(live_repro)
        self.assertIn("kind=LIVENESS", live_out)

        live_log_b = self.root / "liveness_cycle_b.log"
        live_log_b.write_text(
            "Error: Temporal property L_FreeAgain was violated.\n"
            "State 1: <Initial predicate>\n/\\ v_alice = FALSE\n/\\ v_bob = FALSE\n"
            "State 2: <A_TakeAlice line 10, col 5 to line 12, col 22 of module System>\n/\\ v_alice = TRUE\n/\\ v_bob = FALSE\n"
            "Back to state 1\n",
            encoding="utf-8",
        )
        live_repro_b = self.root / "repro_live_b.kova"
        self.invoke("sim-repro", live_log_b, mapping, "--model", "BoundedLock", "--out", live_repro_b)
        live_out_b = self.run_generated_repro(live_repro_b)
        self.assertNotEqual(live_out.split("transcript_hash=")[-1].strip(),
                            live_out_b.split("transcript_hash=")[-1].strip())

        # Control characters in model name and trace values use valid Kova escapes and compile+run.
        ctrl_model = "Ctrl\b\f\x01\t\"\\"
        ctrl_log = self.root / "ctrl.log"
        ctrl_log.write_text(
            "Error: Invariant I_Exclusive is violated.\n"
            "State 1: <Initial predicate>\n/\\ v_msg = \"a\\bb\\fc\\t\\\"d\\\\\"\n",
            encoding="utf-8",
        )
        ctrl_repro = self.root / "repro_ctrl.kova"
        self.invoke("sim-repro", ctrl_log, mapping, "--model", ctrl_model, "--out", ctrl_repro)
        ctrl_text = ctrl_repro.read_text(encoding="utf-8")
        self.assertIn("\\x08", ctrl_text)
        self.assertIn("\\x0c", ctrl_text)
        self.assertIn("\\x01", ctrl_text)
        self.run_generated_repro(ctrl_repro)

        # Multi-byte UTF-8 Unicode is preserved verbatim and distinct values yield distinct hashes.
        uni_a = self.root / "uni_a.log"
        uni_b = self.root / "uni_b.log"
        uni_a.write_text("Error: Invariant I_Exclusive is violated.\nState 1: <Initial predicate>\n/\\ v_msg = \"héllo 世界\"\n",
                         encoding="utf-8")
        uni_b.write_text("Error: Invariant I_Exclusive is violated.\nState 1: <Initial predicate>\n/\\ v_msg = \"héllo 宇宙\"\n",
                         encoding="utf-8")
        uni_repro_a = self.root / "repro_uni_a.kova"
        uni_repro_b = self.root / "repro_uni_b.kova"
        self.invoke("sim-repro", uni_a, mapping, "--model", "模型_αβ", "--out", uni_repro_a)
        self.invoke("sim-repro", uni_b, mapping, "--model", "模型_αβ", "--out", uni_repro_b)
        self.assertIn("héllo 世界", uni_repro_a.read_text(encoding="utf-8"))
        self.assertIn("模型_αβ", uni_repro_a.read_text(encoding="utf-8"))
        uni_out_a = self.run_generated_repro(uni_repro_a)
        uni_out_b = self.run_generated_repro(uni_repro_b)
        self.assertNotEqual(uni_out_a.split("transcript_hash=")[-1].strip(),
                            uni_out_b.split("transcript_hash=")[-1].strip())

        # Reject empty traces, invalid Back to state markers (zero/neg/malformed/overflow/duplicate), and bad targets.
        empty_log = self.root / "empty.log"
        empty_log.write_text("Error: Deadlock reached.\n", encoding="utf-8")
        self.assertEqual(self.invoke("sim-repro", empty_log, mapping, code=2)["code"], "SV_TRACE")
        for marker in ("Back to state", "Back to state   ", "Back to state 0", "Back to state -1",
                       "Back to state abc", "Back to state 2x", "Back to state 99999999999",
                       "Back to state 1\nBack to state 1"):
            with self.subTest(marker=marker):
                mlog = self.root / "bad_marker.log"
                mlog.write_text(
                    "Error: Temporal property L_FreeAgain was violated.\n"
                    "State 1: <Initial predicate>\n/\\ v_alice = FALSE\n"
                    f"{marker}\n",
                    encoding="utf-8",
                )
                self.assertEqual(self.invoke("diagnose", mlog, mapping, code=2)["code"], "SV_TRACE")
                self.assertEqual(self.invoke("sim-repro", mlog, mapping, code=2)["code"], "SV_TRACE")
        bad_back_log = self.root / "bad_back.log"
        bad_back_log.write_text(
            "Error: Temporal property L_FreeAgain was violated.\n"
            "State 1: <Initial predicate>\n/\\ v_alice = FALSE\n"
            "Back to state 9\n",
            encoding="utf-8",
        )
        self.assertEqual(self.invoke("sim-repro", bad_back_log, mapping, code=2)["code"], "SV_TRACE")

        # KOVA_DECISION_CAP (256) boundary: 255 cyclic states succeed; 256 cyclic / 257 noncyclic fail.
        def write_long_trace(name, count, back=None):
            lines = ["Error: Temporal property L_FreeAgain was violated."]
            for idx in range(1, count + 1):
                hdr = "<Initial predicate>" if idx == 1 else "<A_TakeAlice line 10, col 5 to line 12, col 22 of module System>"
                lines.append(f"State {idx}: {hdr}")
                lines.append(f"/\\ v_step = {idx}")
            if back is not None:
                lines.append(f"Back to state {back}")
            p = self.root / name
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return p

        ok_255 = self.root / "repro_255.kova"
        self.invoke("sim-repro", write_long_trace("t255.log", 255, back=1), mapping, "--out", ok_255)
        self.run_generated_repro(ok_255)
        self.assertEqual(
            self.invoke("sim-repro", write_long_trace("t256c.log", 256, back=1), mapping, code=2)["code"],
            "SV_TRACE",
        )
        self.assertEqual(
            self.invoke("sim-repro", write_long_trace("t257.log", 257), mapping, code=2)["code"],
            "SV_TRACE",
        )

        # Reject --emit-sim-repro destinations colliding with reserved evidence, input dir descriptor, or --protect-path.
        for bad_target in (
            self.out / "System.tla",
            self.out / "System.cfg",
            self.out / "C_0.cfg",
            self.out / "diagnostics.json",
            self.out / "receipt.json",
            self.out / "sourcemap.json",
            self.out / "smir.json",
            self.out / ".kova-verify.lock",
            MODEL,
        ):
            with self.subTest(bad_target=bad_target):
                self.assertEqual(
                    self.invoke("check", MODEL, "--out", self.out, "--emit-only",
                                "--emit-sim-repro", bad_target, code=2)["code"],
                    "SV_OUTPUT",
                )
        # Directory input resolves to verify/lock.verify.json before collision check.
        self.assertEqual(
            self.invoke("check", HERE, "--out", self.out, "--emit-only",
                        "--emit-sim-repro", MODEL, code=2)["code"],
            "SV_OUTPUT",
        )
        # --protect-path blocks overwriting the original .kova source.
        orig_kova = self.root / "orig.kova"
        orig_kova.write_text("// sentinel\n", encoding="utf-8")
        self.assertEqual(
            self.invoke("check", MODEL, "--out", self.out, "--emit-only",
                        "--emit-sim-repro", orig_kova, "--protect-path", orig_kova, code=2)["code"],
            "SV_OUTPUT",
        )
        # Fresh non-existent --out directory with ./ and .. path components still catches collisions.
        fresh_out = self.root / "fresh" / "dir"
        self.assertFalse(fresh_out.exists())
        for tricky in (
            str(fresh_out / "." / "System.tla"),
            str(self.root / "fresh" / "sub" / ".." / "dir" / "." / "System.tla"),
        ):
            with self.subTest(tricky=tricky):
                self.assertEqual(
                    self.invoke("check", MODEL, "--out", fresh_out, "--emit-only",
                                "--emit-sim-repro", tricky, code=2)["code"],
                    "SV_OUTPUT",
                )
        self.assertFalse(fresh_out.exists())
        # Symlink after `..` traversal through a missing directory must still resolve and block overwrite.
        actual_dir = self.root / "actual" / "src"
        actual_dir.mkdir(parents=True)
        actual_model = actual_dir / "model.kova"
        actual_model.write_text("// protected\n", encoding="utf-8")
        alias_dir = self.root / "alias"
        alias_dir.symlink_to(self.root / "actual", target_is_directory=True)
        missing_out = self.root / "fresh_sym"
        symlink_repro = str(missing_out / ".." / "alias" / "src" / "model.kova")
        self.assertEqual(
            self.invoke("check", MODEL, "--out", missing_out, "--emit-only",
                        "--emit-sim-repro", symlink_repro, "--protect-path", actual_model, code=2)["code"],
            "SV_OUTPUT",
        )
        self.assertFalse(missing_out.exists())
        self.assertEqual(actual_model.read_text(encoding="utf-8"), "// protected\n")

        # check --emit-sim-repro emits repro only on COUNTEREXAMPLE and hashes it in receipt.json.
        emitted_repro = self.root / "should_not_exist.kova"
        self.check(MODEL, "--emit-only", "--emit-sim-repro", emitted_repro)
        self.assertFalse(emitted_repro.exists())

        stub_repro = self.root / "stub_repro.kova"
        trace_bin = self.root / "trace_bin"
        trace_bin.mkdir()
        java = trace_bin / "java"
        java.write_text("""#!/bin/sh
case "$*" in
    *tla2sany.SANY*) echo 'Semantic processing of module System'; exit 0 ;;
esac
printf '%s\n' \\
  'TLC2 Version stub' \\
  'Error: Invariant I_Exclusive is violated.' \\
  'Error: The behavior up to this point is:' \\
  'State 1: <Initial predicate>' \\
  '/\\ v_alice = FALSE' \\
  '/\\ v_bob = FALSE' \\
  'State 2: <A_TakeAlice line 10, col 5 to line 12, col 22 of module System>' \\
  '/\\ v_alice = TRUE' \\
  '/\\ v_bob = FALSE' \\
  'State 3: <A_TakeBob line 14, col 5 to line 16, col 20 of module System>' \\
  '/\\ v_alice = TRUE' \\
  '/\\ v_bob = TRUE'
exit 12
""", encoding="utf-8")
        java.chmod(0o755)
        env = dict(ENV, KOVA_TLC_JAR=str(java), PATH=str(trace_bin))
        rec = self.check(MODEL, "--emit-sim-repro", stub_repro, env=env, code=1)
        self.assertTrue(stub_repro.exists())
        self.assertEqual(rec["sim_repro_path"], str(stub_repro))
        self.assertEqual(rec["sim_repro_sha256"], digest(stub_repro))
        self.run_generated_repro(stub_repro)

        # Counterexample with no state lines fails SV_TRACE rather than emitting a bogus repro.
        no_state_repro = self.root / "no_state_repro.kova"
        env_empty = dict(self.stub_tlc(), STAGE="main", STATUS="12", VIOLATION="Invariant I_Exclusive is violated.")
        self.assertEqual(
            self.invoke("check", MODEL, "--out", self.out, "--emit-sim-repro", no_state_repro,
                        env=env_empty, code=2)["code"],
            "SV_TRACE",
        )
        self.assertFalse(no_state_repro.exists())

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
