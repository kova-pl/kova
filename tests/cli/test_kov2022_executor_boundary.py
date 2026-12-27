"""Ordinary-package executor boundary checks for KOV-2022."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser()
parser.add_argument("kova", nargs="?", default=os.environ.get("KOVA_BIN"))
parser.add_argument("probe", nargs="?")
parser.add_argument("--skip-probe", action="store_true")
args, remaining = parser.parse_known_args()
if not args.kova:
    parser.error("a Kova compiler is required")
if not args.probe and not args.skip_probe:
    parser.error("a runtime probe is required unless --skip-probe is specified")
KOVA = Path(args.kova).resolve()
PROBE = Path(args.probe).resolve() if args.probe else None
sys.argv[1:] = remaining


class Kov2022ExecutorBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="kov2022-")
        cls.ws = Path(cls.temp.name) / "ws"
        shutil.copytree(ROOT / "tests/fixtures/kov1994", cls.ws)
        shutil.copyfile(ROOT / "tests/fixtures/kov2022/executor_probe.kova", cls.ws / "src/main.kova")
        env = os.environ.copy()
        env.update(KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                   KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"))
        rsp = KOVA.with_name("keel_backend_libs.rsp")
        if rsp.is_file():
            env.setdefault("KEEL_BACKEND_RSP", str(rsp))
        exe = cls.ws / ("probe.exe" if os.name == "nt" else "probe")
        subprocess.run([str(KOVA), "build", ".", "--opt=0", "-o", str(exe)],
                       cwd=cls.ws, env=env, check=True, capture_output=True, text=True, timeout=240)
        cls.runs = []
        for _ in range(2):
            run = subprocess.run([str(exe)], cwd=cls.ws, env=env, check=True,
                                 capture_output=True, text=True, timeout=60)
            cls.runs.append([json.loads(line.removeprefix("KOV2022 "))
                             for line in run.stdout.splitlines() if line.startswith("KOV2022 ")])
        cls.trace_records = []
        if PROBE:
            order = next(r["order"] for r in cls.runs[0] if r["case"] == "deterministic")
            run = subprocess.run([str(PROBE), "--json", "--det-order", ",".join(map(str, order))],
                                 check=True, capture_output=True, text=True, timeout=120)
            cls.trace_records = [json.loads(line) for line in run.stdout.splitlines()]


    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_ordinary_package_three_policies(self):
        for run in self.runs:
            pairs = [(r.get("policy"), r["case"]) for r in run if "policy" in r]
            self.assertCountEqual(pairs, [(p, c) for p in ("local_pump", "thread_pool", "deterministic")
                                          for c in ("publish", "cancel", "failure", "close")])

    def test_deterministic_replay(self):
        orders = [[r["order"] for r in run if r["case"] == "deterministic"] for run in self.runs]
        self.assertEqual(orders[0], orders[1])
        self.assertEqual(len(orders[0]), 1)
        self.assertCountEqual(orders[0][0], [1, 2])

    def test_policy_lifecycle_equivalence(self):
        for run in self.runs:
            for case in ("publish", "cancel", "failure", "close"):
                results = [{k: v for k, v in r.items() if k != "policy"}
                           for r in run if r["case"] == case]
                self.assertEqual(len(results), 3)
                self.assertTrue(all(r == results[0] for r in results))


    def traces(self):
        if not PROBE:
            self.skipTest("runtime probe explicitly skipped")
        return [r for r in self.trace_records if r["type"] == "trace"]

    def test_m23_trace_equivalence(self):
        traces = self.traces()
        self.assertEqual(len(traces), 15)
        for case in ("success", "cancel", "failure", "blocking_ffi", "noncooperative"):
            records = [r for r in traces if r["case"] == case]
            self.assertCountEqual([r["policy"] for r in records], ["local_pump", "thread_pool", "deterministic"])
            for r in records:
                names = [e["name"] for e in r["events"]]
                self.assertEqual(names.count("init"), 1)
                self.assertEqual(names.count("cleanup_commit"), 1)
                self.assertEqual(names.count("destroy_complete"), 1)
                self.assertLess(names.index("init"), names.index("resume_enter"))
                self.assertLess(names.index("cleanup_commit"), names.index("destroy_complete"))
                if case == "failure": self.assertIn("failure_observed", names)
                if case == "cancel": self.assertLess(names.index("cancel_requested"), names.index("cancel_observed"))
            normalized = [[e["name"] for e in r["events"] if e["name"] not in ("submit_result",)] for r in records]
            self.assertTrue(all(events == normalized[0] for events in normalized))
        order = next(r["order"] for r in self.trace_records if r["type"] == "deterministic_order")
        self.assertEqual(order, next(r["order"] for r in self.runs[0] if r["case"] == "deterministic"))

    def test_owner_and_worker_affinity(self):
        for r in self.traces():
            if r["case"] != "success": continue
            events = [e for e in r["events"] if e["name"] in ("init", "resume_enter", "destroy_enter")]
            if r["policy"] == "thread_pool":
                self.assertTrue(all(e["thread"] != r["owner"] for e in events))
            else:
                self.assertTrue(all(e["thread"] == r["owner"] for e in events))

    def test_pump_steps_vs_elapsed(self):
        for r in self.traces():
            self.assertLessEqual(r["pump_returned_steps"], r["pump_requested_steps"])
            events = r["events"]
            enter = next(e["ns"] for e in events if e["name"] == "resume_enter")
            exit_ns = next(e["ns"] for e in events if e["name"] == "resume_exit")
            self.assertGreaterEqual(exit_ns, enter)
            if r["policy"] != "thread_pool":
                self.assertGreaterEqual(r["pump_elapsed_ns"], exit_ns - enter)

    def check_cooperative(self, case):
        for r in (r for r in self.traces() if r["case"] == case):
            names = [e["name"] for e in r["events"]]
            expected = ["resume_enter", "entered", "cancel_requested", "observer_confirmed_still_running",
                        "release", "external_return", "cancel_observed", "destroy_complete"]
            self.assertEqual(sorted(names.index(name) for name in expected), [names.index(name) for name in expected])

    def test_blocking_ffi_is_cooperative(self):
        self.check_cooperative("blocking_ffi")

    def test_compute_is_cooperative(self):
        self.check_cooperative("noncooperative")


if __name__ == "__main__":
    unittest.main()
