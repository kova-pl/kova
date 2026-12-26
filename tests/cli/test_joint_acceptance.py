"""Run with KOVA_BIN set to the public compiler. All inputs are local."""
import json
import os
from pathlib import Path
import shutil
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
        self.assertEqual(self.invoke(exe).stdout.strip(), "retired=1 reused=2 score=42")


if __name__ == "__main__":
    unittest.main()
