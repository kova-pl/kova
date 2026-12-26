"""Run with KOVA_BIN=... python -B -m unittest -v tests.cli.test_kov1989_callback_matrix."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "kov1989"
MATRIX = json.loads((FIXTURES / "call_summary.json").read_text(encoding="utf-8"))
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class CallbackMatrix(unittest.TestCase):
    def test_manifest(self):
        cases = MATRIX["cases"]
        self.assertEqual(MATRIX["schema"], "kova.call-summary-matrix/1")
        self.assertEqual(len(cases), len({case["id"] for case in cases}))
        self.assertEqual({p.stem for p in FIXTURES.glob("*.kova")}, {c["id"] for c in cases})
        for case in cases:
            for field in ("argument_evaluations", "invocations", "retention", "sharing",
                          "effects", "row_escape", "cleanup", "expect"):
                self.assertIn(field, case, case["id"])
            self.assertEqual(case["argument_evaluations"], 1)


def make_test(case):
    def test(self):
        source = FIXTURES / (case["id"] + ".kova")
        args = [str(KOVA), case["mode"]]
        if case["mode"] == "check":
            args.append("--format=json")
        args.append(str(source))
        with tempfile.TemporaryDirectory(prefix="kov1989-") as directory:
            result = subprocess.run(args, cwd=directory, capture_output=True, timeout=90)
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        expected = case["expect"]
        if expected["exit"] == "nonzero":
            self.assertNotEqual(result.returncode, 0, output)
        else:
            self.assertEqual(result.returncode, expected["exit"], output)
        if "codes" in expected:
            diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
            codes = {item["code"] for item in diagnostics}
            self.assertTrue(set(expected["codes"]) <= codes, diagnostics)
        if "stdout" in expected:
            self.assertEqual(result.stdout.decode("utf-8").splitlines(), expected["stdout"])
        if "output_contains" in expected:
            self.assertIn(expected["output_contains"], output)
    return test


for entry in MATRIX["cases"]:
    setattr(CallbackMatrix, "test_" + entry["id"], make_test(entry))


if __name__ == "__main__":
    unittest.main(verbosity=2)
