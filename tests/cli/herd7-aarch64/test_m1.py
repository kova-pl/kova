"""M1 contract tests run without a system Herd7 installation."""
import hashlib
import os
import signal
import subprocess
import sys
import tempfile
import time
from unittest import mock
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[3] / "tools/baselines/herd7-aarch64"
sys.path.insert(0, str(BASE))
import matrix
import m1
from evidence import envelope, parse_exists


class InventoryTests(unittest.TestCase):
    def test_complete(self):
        data = matrix.read_json(BASE / "matrix-v1.json")
        self.assertEqual(len(matrix.validate(data)), 17)
        self.assertIn("migration-local", data["unmapped"])
        self.assertIn("channel-match", data["unmapped"])

    def test_failed_trial_requires_held_gate(self):
        data = matrix.read_json(BASE / "matrix-v1.json")
        row = next(r for r in data["cases"] if r["visibility"] == "try-lock-failed")
        row["reachable"] = r"1:X3=0 /\ 1:X4=1"
        with self.assertRaisesRegex(ValueError, "failed trial"):
            matrix.validate(data)

    def test_missing_duplicate_drift_conflict(self):
        for mutate in (lambda rows: rows.pop(),
                       lambda rows: rows.append(rows[0]),
                       lambda rows: rows[0].update(expected="Sometimes"),
                       lambda rows: rows[0].update(events="none"),
                       lambda rows: rows[0].update(sha256=""),
                       lambda rows: rows[0].update(reachable="")):
            data = matrix.read_json(BASE / "matrix-v1.json")
            mutate(data["cases"])
            with self.assertRaises(ValueError):
                matrix.validate(data)


SAMPLE = """Test P Allowed
States 2
1:X0=0;
1:X0=1;
Ok
Witnesses
Positive: 2 Negative: 1
Condition exists (1:X0=1)
Observation P Sometimes 2 1
Time P 0.01
Hash=0123456789abcdef0123456789abcdef
"""


class EvidenceTests(unittest.TestCase):
    def test_verdicts(self):
        for value, verdict, counts in [(1, "Sometimes", "2 1"), (2, "Never", "0 3"),
                                       (0, "Always", "3 0")]:
            predicate = f"exists (1:X0={value})"
            output = SAMPLE.replace("exists (1:X0=1)", predicate)
            if verdict == "Always":
                output = output.replace("1:X0=1;\n", "").replace("States 2", "States 1")
            if verdict == "Never":
                output = output.replace("Ok", "No")
            output = output.replace("Sometimes 2 1", verdict + " " + counts)
            output = output.replace("2 Negative: 1", counts.replace(" ", " Negative: "))
            parsed = parse_exists(output, "P", predicate)
            self.assertEqual(parsed["verdict"], verdict)
            self.assertEqual(parsed["positive"] + parsed["negative"], 3)

    def test_no_evidence_no_success(self):
        for output in ("", SAMPLE * 2, SAMPLE.replace("Sometimes", "Maybe"),
                       SAMPLE.replace("States 2", "States 0"),
                       SAMPLE.replace("1:X0=0;\n", ""), SAMPLE.replace("exists", "~exists"),
                       SAMPLE.replace("Positive: 2", "Positive: 0"),
                       SAMPLE.replace("Observation P", "Observation Q"),
                       SAMPLE.replace("1:X0=1;", "1:X0=2;")):
            with self.assertRaises(ValueError):
                parse_exists(output, "P", "exists (1:X0=1)")

    def test_non_upgrade(self):
        for status, expected in (("timeout", "TIMEOUT"), ("cancelled", "PARTIAL"),
                                 ("parse_error", "INFRA_ERROR"), ("conflict", "FAILED"),
                                 ("ok", "NOT_CHECKED")):
            result = envelope(status, "test")
            self.assertEqual(result["verify"]["verdict"], expected)
            self.assertFalse(result["verify"]["proved"])
            self.assertFalse(result["optimization_allowed"])
            self.assertFalse(result["hardware_verified"])


class DifferentialTests(unittest.TestCase):
    def setUp(self):
        self.matrix = BASE / "matrix-v1.json"
        self.cases = matrix.validate(matrix.read_json(self.matrix))
        self.capture = matrix.read_json(Path(__file__).with_name("m1-capture.json"))

    def test_locked_replay(self):
        self.assertEqual(self.capture["kind"], "model-replay")
        self.assertEqual(self.capture["matrix_sha256"], matrix.digest(self.matrix))
        self.assertEqual(self.capture["runs"].keys(), self.cases.keys())
        for name, row in self.cases.items():
            run = self.capture["runs"][name]
            self.assertEqual(hashlib.sha256(run["stdout"].encode("utf-8")).hexdigest(),
                             run["sha256"])
            result = m1.assess(row, run["stdout"])
            self.assertEqual(result["model_status"], "ok", name)
            self.assertTrue(result["observation"]["reachable_witnesses"])
            if row["role"] == "both-relaxed":
                self.assertGreater(result["observation"]["positive"], 0)

    def test_dead_premise_and_wrong_verdict(self):
        name = "MP+rel+acq"
        for change in (dict(reachable="1:X0=2"), dict(expected="Sometimes")):
            row = {**self.cases[name], **change}
            result = m1.assess(row, self.capture["runs"][name]["stdout"])
            self.assertEqual(result["model_status"], "conflict")

    def test_special_gate_requires_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "report.json"
            process = subprocess.run(
                [sys.executable, "-B", str(BASE / "m1.py"), "--herd7",
                 str(Path(tmp) / "missing"), "--output", str(output)],
                capture_output=True, encoding="utf-8", timeout=60)
            self.assertNotEqual(process.returncode, 0)
            report = matrix.read_json(output)
            self.assertFalse(report["passed"])
            self.assertEqual(len(report["cases"]), len(self.cases))
            self.assertEqual({c["evidence"]["model_status"] for c in report["cases"]},
                             {"missing_tool"})

    @unittest.skipUnless(hasattr(signal, "setitimer"), "requires POSIX signals")
    def test_interrupted_case_keeps_failed_snapshots(self):
        for status, budget in (("timeout", "1"), ("cancelled", "60")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "reports/m1.json"
                snapshots = []

                def execute(*args):
                    snapshot = matrix.read_json(output)
                    self.assertFalse(snapshot["passed"])
                    self.assertEqual(len(snapshot["cases"]), len(snapshots))
                    snapshots.append(snapshot)
                    if len(snapshots) == 3:
                        if status == "cancelled":
                            os.kill(os.getpid(), signal.SIGTERM)
                        else:
                            time.sleep(3)
                        self.fail("blocked case was not interrupted")
                    return {}, envelope("ok", "matched")

                argv = ["m1", "--output", str(output), "--total-timeout", budget]
                with mock.patch.object(sys, "argv", argv), mock.patch.object(
                        m1, "execute", side_effect=execute):
                    self.assertEqual(m1.main(), 1)
                report = matrix.read_json(output)
                self.assertEqual(len(snapshots), 3)
                self.assertFalse(report["passed"])
                self.assertEqual(report["cases"], snapshots[-1]["cases"])
                self.assertEqual(report["error"]["model_status"], status)
                self.assertIn("timeout" if status == "timeout" else "SIGTERM",
                              report["error"]["detail"])

    def test_cancelled_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "cancelled.json"
            with mock.patch.object(sys, "argv", ["m1", "--output", str(output)]), \
                    mock.patch.object(m1, "execute", side_effect=KeyboardInterrupt):
                self.assertNotEqual(m1.main(), 0)
            report = matrix.read_json(output)
            self.assertFalse(report["passed"])
            self.assertEqual(report["error"]["model_status"], "cancelled")
