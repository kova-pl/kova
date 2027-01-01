import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_solver import solve, Failure, parse_solver_version


Z3 = shutil.which(os.environ.get("Z3_BIN") or "z3")


def counter():
    path = Path(__file__).parent / "fixtures/bmc_model/counter.json"
    graph = json.loads(path.read_text(encoding="utf-8"))
    graph["check"]["max_steps"] = 4
    return graph


class SolverTests(unittest.TestCase):
    @unittest.skipUnless(Z3, "requires Z3")
    def test_prefix(self):
        graph = counter()
        graph["safety_goals"].append(dict(id="safe", holds_in=["s0", "s1", "s2"]))
        schedule = Schedule(graph, deadlock=True)
        for k in (0, 1):
            self.assertEqual(solve(schedule, k, solver=Z3)[1]["below_two"]["status"], "bounded_safe")
        for k in (2, 3, 4):
            results = solve(schedule, k, solver=Z3)[1]
            self.assertEqual(results["below_two"]["path"]["states"], [0, 1, 2])
            self.assertEqual(results["safe"]["completed_depth"], 2)
            self.assertEqual(results["deadlock"]["empty_frontier"], 3 if k > 2 else None)
        graph["init"] = ["s2"]
        self.assertEqual(solve(Schedule(graph), 0, solver=Z3)[1]["below_two"]["status"], "failed")

    def test_missing_and_budget(self):
        for k, message in ((-1, "budget"), (5, "budget"), (0, "unavailable")):
            with self.assertRaisesRegex(Failure, message):
                solve(Schedule(counter()), k, solver="/missing/z3")

    @unittest.skipUnless(os.name == "posix", "shell fixtures")
    def test_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "solver"
            pid = Path(tmp) / "pid"
            for script, reason in [("echo unknown", "unknown"), ("echo unsat", "empty_initial"),
                                   ("echo sat; echo unsat; exit 1", "solver_error"),
                                   ("exec sleep 20", "timeout"), ("exec sleep 20", "cancelled")]:
                file.write_text(f"""#!/bin/sh
echo $$ > '{pid}'
read version
echo '(:version "1.0")'
while read line; do [ "$line" = "(check-sat)" ] && break; done
{script}
""", encoding="utf-8", newline="\n")
                file.chmod(0o755)
                start = time.monotonic()
                budget_ms = 400 if reason in ("timeout", "cancelled") else 5000
                with self.assertRaisesRegex(Failure, reason):
                    solve(Schedule(counter()), 0, str(file), budget_ms,
                          lambda: reason == "cancelled" and time.monotonic() - start > .1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid.read_text(encoding="utf-8")), 0)

    def test_parse_solver_version_decorated(self):
        for raw, expected in (
            ('(:version "4.13.4")\n', "4.13.4"),
            ('(:version "4.13.4 - build hashcode 564c9e0b")\n', "4.13.4 - build hashcode 564c9e0b"),
            ('(:version "5.4.1-rc1")\n', "5.4.1-rc1"),
            ('(:version "5.5.0 - 64 bit")\r\n', "5.5.0 - 64 bit"),
            ('(:version "4.13.4 (build 1234)")\n', "4.13.4 (build 1234)"),
            ('(:version "4.13.4 - build: abc123")\n', "4.13.4 - build: abc123"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_solver_version(raw), expected)
        for bad in ('(:version "")\n', '(:version "abc")\n', '(:version "4.13.4") extra\n'):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(Failure, "solver_error"):
                    parse_solver_version(bad)
