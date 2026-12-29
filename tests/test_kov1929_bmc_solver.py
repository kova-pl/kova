import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_solver import solve, Failure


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
                with self.assertRaisesRegex(Failure, reason):
                    solve(Schedule(counter()), 0, str(file), 400,
                          lambda: reason == "cancelled" and time.monotonic() - start > .1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid.read_text(encoding="utf-8")), 0)
