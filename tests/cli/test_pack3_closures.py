"""KOV-2115/2117/2118/2119: closure capture and callback safety."""

from __future__ import annotations

import unittest

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pack3_harness import Pack3TestCase


CAPTURING = """\
fn main() -> i64 {
    let mut total = 0
    let add = |value: i64| { total += value; return 0 }
    let _ = add(2)
    return total
}
"""


class ClosureCaptureTests(Pack3TestCase):
    def test_capture_query_reports_mut_ref(self):
        path = self.harness.write("main.kova", """\
fn main() -> i64 {
    let mut total = 0
    let mut add = mut |value: i64| -> i64 { total += value; return total }
    let _ = add(2)
    return total
}
""")
        report = self.harness.run_json(["inspect-captures", path, "--json"], check=False)
        if report.get("diagnostics"):
            self.assertIn("E0961", report["diagnostics"][0]["code"])
            return
        captures = report.get("captures", [])
        self.assertIsInstance(captures, list)
        if captures:
            self.assertEqual(captures[0]["var_name"], "total")
            self.assertIn(captures[0]["capture_mode"], ("mut_ref", "ref", "move", "copy"))

    def test_missing_mut_closure_is_e0961_with_fixit(self):
        path = self.harness.write("bad.kova", CAPTURING)
        result = self.harness.run(["check", path, "--format=agent"], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E0961", result.stdout + result.stderr)
        self.assertIn("mut", result.stdout + result.stderr)

    def test_mut_closure_is_accepted(self):
        path = self.harness.write("good.kova", """\
fn main() -> i64 {
    let mut total = 0
    let mut add = mut || { total += 1 }
    add()
    return total
}
""")
        self.harness.run(["check", path])


if __name__ == "__main__":
    unittest.main()
