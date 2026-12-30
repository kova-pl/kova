"""Ordinary-package executor boundary checks for KOV-2022."""
import argparse
import copy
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
if PROBE and os.name == "nt" and PROBE.suffix.lower() != ".exe":
    PROBE = PROBE.with_suffix(".exe")
sys.argv[1:] = remaining

def _no_unsupported_evidence(record):
    if record.get("preempted") is True:
        raise ValueError("preemption is not established")
    if any("pressure" in str(k).lower() for k in record):
        raise ValueError("pressure fields are outside this contract")
    if "task_kind" in record and record["task_kind"] != "stackless":
        raise ValueError("only stackless tasks are covered")


def validate_admission_record(record, contract):
    _no_unsupported_evidence(record)
    if not set(contract["required_record_fields"]).issubset(record):
        raise ValueError("missing admission field")
    if record["schema_version"] != contract["schema_version"]:
        raise ValueError("schema version")
    if record["task_kind"] != contract["task_kind"]:
        raise ValueError("task kind")
    if record["policy"] not in contract["policies"] or record["executor"] not in contract["executors"]:
        raise ValueError("unknown policy or executor")
    if record["executor"] != ("pool" if record["policy"] == "thread_pool" else "local_pump"):
        raise ValueError("policy/executor mismatch")
    if record["entrypoint"] not in contract["entrypoints"]:
        raise ValueError("unknown entrypoint")
    if record["workers_requested"] != (1 if record["executor"] == "pool" else 0):
        raise ValueError("unexpected worker configuration")
    if type(record["attempt_id"]) is not int or record["attempt_id"] <= 0 or type(record["task_id"]) is not int or record["task_id"] <= 0:
        raise ValueError("invalid attempt or task identity")
    if type(record["limit_requested"]) is not int or record["limit_requested"] < 0:
        raise ValueError("invalid limit")
    if record["case"] not in contract["expected_cases"] or record["status"] != contract["expected_cases"][record["case"]]:
        raise ValueError("case status mismatch")
    accepted = record["status"] == contract["statuses"]["accepted"]
    if record["accepted"] is not accepted or record["published"] is not accepted:
        raise ValueError("status/ownership mismatch")
    if record["payload_owner"] != ("runtime" if accepted else "submitter"):
        raise ValueError("payload owner")
    frame = record["entrypoint"] == "m23_frame"
    if (record["init_count"], record["resume_count"], record["destroy_complete_count"]) != (
            int(accepted and frame), int(accepted), int(accepted and frame)):
        raise ValueError("execution counts contradict admission")
    if record["active_source"] == "manager_stackless_only_quiescent":
        if not isinstance(record["active_before"], int) or not isinstance(record["active_after"], int):
            raise ValueError("missing quiescent counts")
        if record["active_before"] < 0 or record["active_after"] != record["active_before"] + int(accepted):
            raise ValueError("active count mismatch")
        if record["case"] in ("capacity_full", "full_and_closed", "isolation_rejected"):
            if record["limit_requested"] != 2 or record["active_before"] != 2:
                raise ValueError("case lacks a full capacity snapshot")
    elif record["active_source"] == "not_sampled_concurrent":
        if record["active_before"] is not None or record["active_after"] is not None:
            raise ValueError("unsupported active snapshot")
    else:
        raise ValueError("unknown active source")


def validate_lifecycle(record, contract):
    _no_unsupported_evidence(record)
    if record["policy"] not in contract["policies"]:
        raise ValueError("unknown policy")
    if record["pump_returned_steps"] < 0 or record["pump_returned_steps"] > record["pump_requested_steps"]:
        raise ValueError("pump budget exceeded")
    events = record["events"]
    names = [event["name"] for event in events]
    if record.get("accepted", True) is False:
        if any(name in names for name in ("init", "resume_enter", "destroy_complete")):
            raise ValueError("rejected task executed")
        return
    for name in ("submit_begin", "init", "cleanup_commit", "destroy_enter", "destroy_complete", "join_complete"):
        if names.count(name) != 1:
            raise ValueError("missing or repeated " + name)
    if not names.count("resume_enter") or names.count("resume_enter") != names.count("resume_exit"):
        raise ValueError("invalid resumes")
    if not (names.index("submit_begin") < names.index("init") < names.index("resume_enter")
            < names.index("cleanup_commit") < names.index("destroy_enter")
            < names.index("destroy_complete") < names.index("join_complete")):
        raise ValueError("invalid lifecycle order")
    if any(i > names.index("destroy_complete") for i, name in enumerate(names) if name == "resume_enter"):
        raise ValueError("resume after destroy")
    if "cancel_observed" in names and ("cancel_requested" not in names or names.index("cancel_requested") > names.index("cancel_observed")):
        raise ValueError("cancel observation lacks request")
    if record["case"] in ("cancel", "blocking_ffi", "noncooperative") and names.count("cancel_observed") != 1:
        raise ValueError("missing cancellation observation")
    if record["policy"] != "thread_pool":
        for event in events:
            if event["name"] in ("init", "resume_enter", "destroy_enter") and event["thread"] != record["owner"]:
                raise ValueError("local frame executed on foreign thread")


def validate_replay(actual, expected):
    if actual != expected or sorted(actual) != [1, 2]:
        raise ValueError("same-seed deterministic order changed")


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
        cls.contract = json.loads((ROOT / "tests/fixtures/kov2022/contract-v1.json").read_text(encoding="utf-8"))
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
                validate_lifecycle(r, self.contract)
                names = [e["name"] for e in r["events"]]
                self.assertEqual(names.count("init"), 1)
                self.assertEqual(names.count("cleanup_commit"), 1)
                self.assertEqual(names.count("destroy_complete"), 1)
                self.assertLess(names.index("init"), names.index("resume_enter"))
                self.assertLess(names.index("cleanup_commit"), names.index("destroy_complete"))
                if case == "failure": self.assertIn("failure_observed", names)
                if case == "cancel": self.assertLess(names.index("cancel_requested"), names.index("cancel_observed"))
            normalized = [[e["name"] for e in r["events"] if e["name"] not in ("submit_result", "sentinel_complete")] for r in records]
            self.assertTrue(all(events == normalized[0] for events in normalized))
        order = next(r["order"] for r in self.trace_records if r["type"] == "deterministic_order")
        validate_replay(order, next(r["order"] for r in self.runs[0] if r["case"] == "deterministic"))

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
            self.assertEqual(r["resume_enter_ns"], enter)
            self.assertEqual(r["resume_exit_ns"], exit_ns)
            self.assertEqual(r["continuous_resume_ns"], exit_ns - enter)
            if r["policy"] != "thread_pool":
                self.assertGreaterEqual(r["pump_elapsed_ns"], exit_ns - enter)

    def check_cooperative(self, case):
        for r in (r for r in self.traces() if r["case"] == case):
            names = [e["name"] for e in r["events"]]
            expected = ["resume_enter", "entered", "cancel_requested", "observer_confirmed_still_running",
                        "release", "external_return", "cancel_observed", "destroy_complete"]
            self.assertEqual(sorted(names.index(name) for name in expected), [names.index(name) for name in expected])
            self.assertEqual(names.count("sentinel_complete"), 1)
            self.assertLess(names.index("release"), names.index("sentinel_complete"))
            self.assertLess(names.index("sentinel_complete"), names.index("join_complete"))

    def test_blocking_ffi_is_cooperative(self):
        self.check_cooperative("blocking_ffi")

    def test_compute_is_cooperative(self):
        self.check_cooperative("noncooperative")


    def test_admission_matrix(self):
        if not PROBE:
            self.skipTest("runtime probe explicitly skipped")
        records = [r for r in self.trace_records if r["type"] == "admission"]
        self.assertEqual(len({r["attempt_id"] for r in records}), len(records))
        for record in records:
            validate_admission_record(record, self.contract)
        for executor in self.contract["executors"]:
            subset = [r for r in records if r["executor"] == executor]
            self.assertEqual({r["case"] for r in subset}, set(self.contract["expected_cases"]))
            for case in ("entry_then_frame", "frame_then_entry", "capacity_full", "full_and_closed", "closed", "null_entry"):
                self.assertEqual({r["entrypoint"] for r in subset if r["case"] == case}, set(self.contract["entrypoints"]))
            self.assertEqual(len([r for r in subset if r["case"] == "limit_zero" and r["accepted"]]), 3)
            self.assertTrue(any(r["case"] == "capacity_recovery" and r["accepted"] for r in subset))
            self.assertTrue(any(r["case"] == "isolation_other" and r["accepted"] for r in subset))

    def test_reject_invalid_trace(self):
        if PROBE:
            accepted = next(r for r in self.trace_records if r.get("case") == "success" and r.get("policy") == "local_pump")
            canceled = next(r for r in self.trace_records if r.get("case") == "cancel" and r.get("policy") == "local_pump")
            rejected = next(r for r in self.trace_records if r.get("type") == "admission" and not r["accepted"])
        else:
            # Representative records permit validator testing without a runtime executable.
            names = ["submit_begin", "init", "resume_enter", "resume_exit", "cleanup_commit", "destroy_enter", "destroy_complete", "join_complete"]
            accepted = {"policy": "local_pump", "case": "success", "owner": 1, "pump_requested_steps": 1,
                        "pump_returned_steps": 1, "events": [{"name": n, "thread": 1, "ns": i} for i, n in enumerate(names)]}
            canceled = copy.deepcopy(accepted)
            canceled["case"] = "cancel"
            canceled["events"][3:3] = [{"name": "cancel_requested", "thread": 1, "ns": 3}, {"name": "cancel_observed", "thread": 1, "ns": 4}]
            rejected = {"schema_version": 1, "case": "capacity_full", "attempt_id": 1, "task_id": 1,
                        "task_kind": "stackless", "policy": "local_pump", "executor": "local_pump", "entrypoint": "m23_frame",
                        "workers_requested": 0, "limit_requested": 2, "active_before": 2, "active_after": 2,
                        "active_source": "manager_stackless_only_quiescent", "status": 1, "accepted": False, "published": False,
                        "init_count": 0, "resume_count": 0, "destroy_complete_count": 0, "payload_owner": "submitter"}
        validate_lifecycle(accepted, self.contract)
        validate_lifecycle(canceled, self.contract)
        validate_admission_record(rejected, self.contract)
        mutations = []
        r = copy.deepcopy(rejected); r["init_count"] = 1; mutations.append((validate_admission_record, r))
        r = copy.deepcopy(rejected); r["resume_count"] = 1; mutations.append((validate_admission_record, r))
        r = copy.deepcopy(accepted); r["events"] = [e for e in r["events"] if e["name"] != "destroy_complete"]; mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(accepted); r["events"].append(copy.deepcopy(next(e for e in r["events"] if e["name"] == "destroy_complete"))); mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(accepted)
        i = next(i for i, e in enumerate(r["events"]) if e["name"] == "resume_enter")
        j = next(i for i, e in enumerate(r["events"]) if e["name"] == "resume_exit")
        moved = [r["events"][i], r["events"][j]]
        r["events"] = [e for n, e in enumerate(r["events"]) if n not in (i, j)] + moved
        mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(canceled); r["events"] = [e for e in r["events"] if e["name"] != "cancel_requested"]; mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(accepted); next(e for e in r["events"] if e["name"] == "resume_enter")["thread"] = r["owner"] + 1; mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(accepted); r["pump_returned_steps"] = r["pump_requested_steps"] + 1; mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(rejected); r["accepted"] = True; mutations.append((validate_admission_record, r))
        r = copy.deepcopy(accepted); r["preempted"] = True; mutations.append((validate_lifecycle, r))
        r = copy.deepcopy(rejected); r["ws_pressure"] = 1; mutations.append((validate_admission_record, r))
        r = copy.deepcopy(rejected); r["task_kind"] = "native"; mutations.append((validate_admission_record, r))
        for validator, record in mutations:
            with self.subTest(validator=validator.__name__, record=record):
                with self.assertRaises(ValueError): validator(record, self.contract)
        order = next(r["order"] for r in self.runs[0] if r["case"] == "deterministic")
        with self.assertRaises(ValueError): validate_replay(list(reversed(order)), order)


if __name__ == "__main__":
    unittest.main()
