# verify_cmd: if [ -z "$KOVA_BUILD_DIR" ]; then cmake --preset local-dev || exit 1; KOVA_BUILD_DIR=build/local-dev; fi && cmake --build "$KOVA_BUILD_DIR" --target kova && ctest --test-dir "$KOVA_BUILD_DIR" -R '^(kova_p1_65_samples|kova_p1_66_joint_acceptance|kova_stage1_boundary_audit)$' --no-tests=error --output-on-failure && git diff --check
"""Run with KOVA_BIN set to the public compiler. All inputs are local."""
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "examples/joint_acceptance"
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova" + EXE_SUFFIX))).resolve()
Z3 = shutil.which(os.environ.get("Z3_BIN") or "z3")
SOLVER = ["--solver", Z3] if Z3 else ["--emit-only"]


class Acceptance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kova_accept_")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                        KOVA_DAEMON="0", KOVA_OBS_SYMBOL_INDEX=str(self.work / "index.json"))

    def invoke(self, *args, code=0):
        result = subprocess.run(args, cwd=ROOT, env=self.env, capture_output=True,
                                encoding="utf-8", timeout=240)
        detail = (args, result.stdout[-1500:], result.stderr[-1500:])
        if code is None:
            self.assertNotEqual(result.returncode, 0, detail)
        else:
            self.assertEqual(result.returncode, code, detail)
        return result

    def break_purity(self, rules):
        path = self.work / rules.name
        source = rules.read_text(encoding="utf-8")
        path.write_text(source.replace("    return ", '    println("audit")\n    return ', 1),
                        encoding="utf-8")
        return path


class Samples(Acceptance):
    def exercise(self, name, functions, failure):
        source = SAMPLES / (name + ".kova")
        rules = SAMPLES / (name + "_rules.kova")
        exe = self.work / (name + EXE_SUFFIX)
        self.invoke(KOVA, "check", source)
        self.invoke(KOVA, "build", source, "-o", exe)
        broken = self.invoke(exe, "--fail", code=None)
        self.assertRegex(broken.stderr + broken.stdout, r"contract violation: @requires\(" +
                         failure + r".* at .*:[1-9]\d*")
        bad = self.break_purity(rules)
        diag = json.loads(self.invoke(KOVA, "check", "--format=json", bad, code=1).stdout)
        error, = diag["targets"][0]["diagnostics"]
        self.assertEqual((error["code"], Path(error["file"]).name), ("E0209", bad.name))
        self.assertIn(functions[0] + " -> println", error["message"])

        report = json.loads(self.invoke(KOVA, "verify", "--json", *SOLVER, rules).stdout)
        summary = report["summary"]
        self.assertEqual(report["verdict"], "PROVED" if Z3 else "NOT_CHECKED")
        self.assertEqual(summary["skipped_targets"], 0)
        self.assertGreater(summary["goals_total"], 0)
        self.assertEqual(summary["goals_proved"], summary["goals_total"] if Z3 else 0)
        self.assertEqual({r["function"] for r in report["results"] if r["goal"].startswith("ensures")},
                         set(functions))
        print(name, functions, report["verdict"], summary["goals_proved"], "/", summary["goals_total"])
        return exe

    def test_goose_shuffle(self):
        exe = self.exercise("goose_shuffle", ["debit"], "src > 0")
        for _ in range(2):
            trace = json.loads(self.invoke(exe).stdout)
            span, = trace["spans"]
            self.assertEqual(span["name"], "goose.shuffle")
            self.assertTrue(span["trace_id"] and span["span_id"])
            moves = []
            for event in trace["events"]:
                self.assertEqual(event["name"], "record.moved")
                for key in ("trace_id", "span_id"):
                    self.assertEqual(event[key], span[key])
                fields = {f["key"]: int(f["value"]) for f in event["fields"]}
                moves.append((fields["left"], fields["right"], fields["record"]))
            self.assertEqual(moves, [(3, 1, 10), (2, 2, 30), (1, 3, 40), (0, 4, 20)])

    def test_player_manager(self):
        exe = self.exercise("player_manager", ["retire", "permitted"], "mgr.live && handle")
        trace = json.loads(self.invoke(exe).stdout)
        span, = trace["spans"]
        self.assertEqual(span["name"], "player.lifecycle")
        self.assertTrue(span["trace_id"] and span["span_id"])
        transitions = []
        for event in trace["events"]:
            for key in ("trace_id", "span_id"):
                self.assertEqual(event[key], span[key])
            fields = {f["key"]: int(f["value"]) for f in event["fields"]}
            transitions.append((event["name"], fields))
        self.assertEqual(transitions, [
            ("player.activated", {"generation": 1, "score": 7}),
            ("player.retired", {"generation": 1, "next": 2}),
            ("player.reused", {"generation": 2, "score": 42}),
            ("player.retired", {"generation": 2, "next": 3}),
        ])


class Joint(Acceptance):
    rules = SAMPLES / "goose_shuffle_rules.kova"

    def formats(self, command, *args, code=0):
        text = self.invoke(KOVA, command, *args, code=code)
        report = self.invoke(KOVA, command, *args, "--format=json", code=code)
        agent = self.invoke(KOVA, command, *args, "--format=agent", code=code)
        records = [json.loads(line) for line in agent.stdout.splitlines()]
        if not records[0].get("truncated"):
            self.assertLessEqual(len(agent.stdout.encode()), 1024)
        return text.stdout + text.stderr, json.loads(report.stdout), records

    def verify(self, source, verdict, code, *options):
        text, report, (page,) = self.formats("verify", *options, source, code=code)
        self.assertIn("kova verify: " + verdict, text)
        self.assertEqual(report["verdict"], verdict)
        self.assertEqual(report["exit_code"], code)
        for key in ("verdict", "status", "exit_code", "receipt_fresh"):
            self.assertEqual(page[key], report[key])
        for key in ("goals_total", "goals_proved", "skipped_targets"):
            self.assertEqual(page[key], report["summary"][key])
        if not page.get("truncated"):
            self.assertEqual(Path(page["file"]), source)
            self.assertEqual(report["scope"]["target_files"], [page["file"]])
        return text, report, page

    @unittest.skipUnless(Z3, "counterexample requires Z3")
    def test_second_file_failure(self):
        first = self.work / "a_correct.kova"
        second = self.work / "b_broken.kova"
        shutil.copyfile(self.rules, first)
        second.write_text(
            "package broken\n"
            "@ensures(r => r == x)\npub fn wrong(x: i64) -> i64 { return 0 }\n"
            "@ensures(r => r == x)\npub fn later(x: i64) -> i64 { return 1 }\n",
            encoding="utf-8")
        text, report, (page,) = self.formats("verify", *SOLVER, first, second, code=10)
        self.assertEqual(report["verdict"], "FAILED")
        self.assertEqual(page["verdict"], report["verdict"])
        self.assertEqual(Path(report["results"][0]["file"]), first)
        self.assertEqual(report["results"][0]["status"], "proved")
        failed = next(r for r in report["results"] if r["status"] == "failed")
        self.assertEqual(Path(failed["file"]), second)
        for key in ("function", "goal"):
            self.assertEqual(page[key], failed[key])
        if not page.get("truncated"):
            self.assertEqual(page["loc"], page["file"] + ":{line}:{col}".format(**failed))
            self.assertEqual(page["loc"], "{file}:{line}:{col}".format(**failed))
            self.assertIn(page["loc"], text)
        self.assertIn("[FAILED] {function}::{goal}".format(**failed), text)

    def assert_bounded_page(self, report, page):
        self.assertTrue(page["truncated"])
        for key in ("verdict", "status", "exit_code", "receipt_fresh"):
            self.assertEqual(page[key], report[key])
        for key, value in report["summary"].items():
            if key.startswith("goals_") or key == "skipped_targets":
                self.assertEqual(page[key], value)
        self.assertEqual(page["solver_available"], bool(report["solver"]))
        self.assertEqual(page["export_only"], report["scope"]["export_only"])

    def long_path_folder(self):
        # Exercise a long UTF-8 path without requiring Windows long-path support.
        folder = self.work
        if os.name != "nt":
            for _ in range(4):
                folder /= "目录" * 25
            folder.mkdir(parents=True)
        return folder

    @unittest.skipUnless(Z3, "counterexample requires Z3")
    def test_failure_with_skipped_target(self):
        for folder in dict.fromkeys((self.work, self.long_path_folder())):
            with self.subTest(folder=folder):
                pending = folder / "pending.kova"
                broken = folder / "broken.kova"
                pending.write_text(
                    "package mixed\n@ensures(r => r == n)\n"
                    "pub fn pending[T](_tag: T, n: i64) -> i64 { return n }\n",
                    encoding="utf-8")
                broken.write_text(
                    "package mixed\n\n@ensures(r => r == x)\n"
                    "pub fn wrong(x: i64) -> i64 { return 0 }\n", encoding="utf-8")
                _, report, (page,) = self.formats("verify", *SOLVER, pending, broken, code=10)
                self.assertEqual(page["verdict"], "FAILED")
                failed = next(r for r in report["results"] if r["status"] == "failed")
                skipped, = report["skipped_targets"]
                self.assertEqual(page["skipped_function"], skipped["function"])
                for key in ("function", "goal"):
                    self.assertEqual(page[key], failed[key])
                if not page.get("truncated"):
                    self.assertEqual(page["loc"], page["file"] + ":{line}:{col}".format(**failed))
                if folder == self.work and not page.get("truncated"):
                    self.assertEqual(page["loc"], "{file}:{line}:{col}".format(**failed))
                    self.assertEqual(page["skipped_loc"], "{file}:{line}:{col}".format(**skipped))
                else:
                    self.assert_bounded_page(report, page)
                    self.assertTrue(page.get("file") or page.get("skipped_loc"))

    def test_oversized_path(self):
        source = self.long_path_folder() / "pending.kova"
        name = "pending_" + ("x" * 900 if os.name == "nt" else "generic")
        source.write_text(self.rules.read_text(encoding="utf-8") +
                          f"\n@ensures(r => r == n)\npub fn {name}[T](_tag: T, n: i64) -> i64 {{ return n }}\n",
                          encoding="utf-8")
        _, report, (page,) = self.formats("verify", "--emit-only", source)
        self.assert_bounded_page(report, page)
        skipped, = report["skipped_targets"]
        self.assertEqual(page["verdict"], "NOT_CHECKED")
        self.assertGreater(page["goals_emitted"], 0)
        self.assertEqual(page["skipped_targets"], 1)
        self.assertTrue(page["skipped_function"].startswith("pending_"))
        if not page.get("truncated"):
            self.assertTrue(page["file"])
            self.assertEqual(page["loc"], page["file"] + ":{line}:{col}".format(**skipped))

    def test_oversized_diagnostics(self):
        missing = "missing-" + "z" * 1500
        _, report, (page,) = self.formats("verify", "--solver", missing, self.rules, code=2)
        self.assert_bounded_page(report, page)
        self.assertFalse(page["solver_available"])
        self.assertIn("UNAVAILABLE", page["error"])
        receipt = self.work / "receipt.json"
        self.invoke(KOVA, "verify", "--emit-only", "--emit-receipt", receipt, self.rules)
        profile = ('change"\\' if os.name == "nt" else '变更"\\') * 200
        _, report, (page,) = self.formats("verify", "--emit-only", "--check-receipt", receipt,
                                         "--assertion-profile", profile, self.rules, code=11)
        self.assert_bounded_page(report, page)
        self.assertEqual(page["verdict"], "STALE")
        self.assertIn("config_digest", page["stale_reason"])
        self.assertEqual(page["stale_reason_count"], len(report["stale_reasons"]))

    def test_stale_receipt(self):
        source = self.work / self.rules.name
        receipt = self.work / "receipt.json"
        shutil.copyfile(self.rules, source)
        self.invoke(KOVA, "verify", *SOLVER, "--emit-receipt", receipt, source)
        options = [*SOLVER, "--check-receipt", receipt]
        _, _, fresh = self.verify(source, "PROVED" if Z3 else "NOT_CHECKED", 0, *options)
        self.assertTrue(fresh["receipt_fresh"])
        source.write_text(source.read_text(encoding="utf-8").replace("src - 1", "src - 2"),
                          encoding="utf-8")
        text, report, page = self.verify(source, "STALE", 11, *options)
        self.assertFalse(page["receipt_fresh"])
        self.assertIn("source_digest", page["stale_reason"])
        self.assertIn(page["stale_reason"], report["stale_reasons"])
        self.assertIn(page["stale_reason"], text)

    def test_solver_unavailable(self):
        missing = self.work / ("missing-z3" + EXE_SUFFIX)
        text, report, page = self.verify(self.rules, "INFRA_ERROR", 2, "--solver", missing)
        self.assertIn("UNAVAILABLE", page["error"])
        self.assertIn(missing.name, page["error"])
        self.assertEqual(page["error"], report["error"])
        self.assertIn(page["error"], text)
        self.assertEqual(page["goals_proved"], 0)
        if not Z3:
            _, _, automatic = self.verify(self.rules, "INFRA_ERROR", 2)
            self.assertIn("UNAVAILABLE", automatic["error"])

    def test_incomplete_scope(self):
        text, report, page = self.verify(self.rules, "NO_GOALS", 0, *SOLVER, "--filter", "absent")
        self.assertIn("0 verification goal(s) matched", text)
        self.assertEqual(report["scope"]["pattern_filter"], "absent")
        self.assertEqual((page["goals_total"], page["goals_proved"]), (0, 0))
        source = self.work / self.rules.name
        shutil.copyfile(self.rules, source)
        with source.open("a", encoding="utf-8") as file:
            file.write("\n@ensures(r => r == n)\npub fn pending[T](_tag: T, n: i64) -> i64 { return n }\n")
        text, report, page = self.verify(source, "PARTIAL" if Z3 else "NOT_CHECKED",
                                         10 if Z3 else 0, *SOLVER)
        self.assertGreater(page["goals_total"], 0)
        self.assertEqual(page["goals_proved"], page["goals_total"] if Z3 else 0)
        self.assertEqual(page["skipped_targets"], 1)
        skipped, = report["skipped_targets"]
        self.assertEqual(skipped["reason"], "uninstantiated_generic")
        self.assertEqual(page["skipped_function"], "pending")
        self.assertIn("[SKIPPED] pending", text)
        if not page.get("truncated"):
            self.assertIn(page["loc"], text)
            self.assertEqual(page["loc"], "{file}:{line}:{col}".format(**skipped))

    def test_incident_loss(self):
        # Exercise the public decoder with the existing independent KOBS v2 writer.
        if __package__:
            from .test_kova_obs_compiler_dogfood import kova_recording, kova_symbols
        else:
            from test_kova_obs_compiler_dogfood import kova_recording, kova_symbols

        ring = self.work / "incident.kobs"
        symbols = ring.with_suffix(".kova_sym")
        symbols.write_bytes(kova_symbols())
        data = kova_recording([(0x4001, 0, 1, 1000, 0)])
        for lost, coverage, confidence in [(0, "complete", "high"), (3, "partial", "low")]:
            struct.pack_into("<Q", data, 112, lost)
            ring.write_bytes(data)
            text, report, (page,) = self.formats("obs", "inspect", ring, "--symbols", symbols,
                                                 "--card=incident")
            for key, value in dict(kind="incident", lost=lost, coverage=coverage,
                                   confidence=confidence, loc="app.kova:10:7").items():
                self.assertEqual(report[key], value)
                self.assertEqual(page[key], value)
            self.assertEqual(page["capture"], report["capture"])
            self.assertIn(page["capture"], text)
            self.assertIn(page["loc"], text)
            self.assertIn(f"{coverage}  lost={lost}  confidence={confidence}", text)

    def test_effect_repair(self):
        path = self.break_purity(self.rules)
        delta = {}
        for stage, errors in [("before", 1), ("after", 0)]:
            if stage == "after":
                shutil.copyfile(self.rules, path)
            text, report, records = self.formats("check", path, code=errors)
            summary = records.pop()
            diagnostics = report["targets"][0]["diagnostics"]
            self.assertEqual(len(diagnostics), errors)
            self.assertEqual(len(records), errors)
            self.assertEqual(summary["total_errors"], errors)
            self.assertEqual(summary["ok"], not errors)
            if errors:
                error, = diagnostics
                card, = records
                self.assertEqual(error["code"], "E0209")
                self.assertEqual(card["code"], error["code"])
                self.assertEqual(Path(error["file"]), path)
                self.assertEqual(card["loc"], "{file}:{line}:{col}".format(**error))
                self.assertIn("debit", card["msg"])
                self.assertIn(path.name + ":8:5: error[E0209]:", text)
                self.assertIn("debit -> println", error["message"])
                self.assertIn(error["message"], text)
            else:
                self.assertNotIn("E0209", text)
            # Lint is independent of the checker's purity enforcement.
            lint, result, (agent,) = self.formats("lint", path, "--no-baseline")
            self.assertIn("1 target(s), 0 error(s), 0 warning(s)", lint)
            self.assertTrue(result["clean"] and agent["clean"])
            delta[stage] = dict(source=path.read_text(encoding="utf-8"), text=text,
                                diagnostics=diagnostics, agent=records, errors=summary["total_errors"],
                                lint_clean=result["clean"])
        delta["removed"] = [d["code"] for d in delta["before"]["diagnostics"]
                            if d not in delta["after"]["diagnostics"]]
        self.assertEqual(delta["removed"], ["E0209"])
        self.assertEqual(delta["before"]["source"].replace('    println("audit")\n', ""),
                         delta["after"]["source"])
        payload = json.dumps(delta, sort_keys=True)
        print(payload)
        if "KOVA_ACCEPTANCE_DELTA" in os.environ:
            Path(os.environ["KOVA_ACCEPTANCE_DELTA"]).write_text(payload + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
