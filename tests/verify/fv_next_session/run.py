"""Run with KOVA_BIN pointing at the locally built Stage-1 driver."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

KOVA = os.environ["KOVA_BIN"]


class Session(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "example.kova"
        self.solver = self.root / "solver"
        self.calls = self.root / "calls"

    def verify(self, src, *args, code=0):
        self.src.write_text("package example\n" + src)
        cmd = [KOVA, "verify", str(self.src), "--json", *args]
        if self.solver.exists():
            cmd.extend(["--solver", str(self.solver)])
        proc = subprocess.run(cmd, text=True, capture_output=True, timeout=260,
                              env=dict(os.environ, KOVA_VERIFY_CACHE_DIR=str(self.root / "cache")))
        self.assertEqual(proc.returncode, code, (proc.stderr + proc.stdout)[-3000:])
        return json.loads(proc.stdout)

    def install(self, body):
        self.solver.write_text("#!/bin/sh\necho \"$@\" >> " + str(self.calls) +
                               "\nif [ \"$1\" = --version ]; then echo fixture; exit; fi\n" + body)
        self.solver.chmod(0o755)

    def test_deadline(self):
        self.install("""case "$(cat)" in
  *product*) sleep 0.09; echo unknown ;;
  *) echo unsat ;;
esac
""")
        report = self.verify("""
@ensures(result == x * y)
fn product(x: i32, y: i32) -> i32 { return x * y }
@ensures(result == x)
fn same(x: i32) -> i32 { return x }
""", "--timeout-ms", "150", code=10)
        goals = report["results"]
        self.assertEqual(goals[0]["status"], "timeout")
        self.assertIn("32-bit", goals[0]["error"])
        self.assertIn("x * y", goals[0]["error"])
        self.assertEqual(goals[-1]["status"], "proved")
        budgets = [int(line.split("-t:")[1]) for line in self.calls.read_text().splitlines()
                   if "-t:" in line]
        self.assertLess(budgets[1], budgets[0] - 50)
        self.assertGreater(budgets[-1], 120)


if __name__ == "__main__":
    unittest.main()
