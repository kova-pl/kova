"""M1 contract tests run without a system Herd7 installation."""
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[3] / "tools/baselines/herd7-aarch64"
sys.path.insert(0, str(BASE))
import matrix


class InventoryTests(unittest.TestCase):
    def test_complete(self):
        data = matrix.read_json(BASE / "matrix-v1.json")
        self.assertEqual(len(matrix.validate(data)), 17)
        self.assertIn("migration-local", data["unmapped"])
        self.assertIn("channel-match", data["unmapped"])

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


from evidence import envelope, parse_exists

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
