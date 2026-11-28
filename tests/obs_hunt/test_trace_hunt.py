from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import struct
import tempfile
import unittest
import zlib

from scripts.obs_hunt.invariant_templates import (
    DynamicInvariantMiner,
    FieldSpec,
    SemanticDim,
    establishment_vc,
    synthesize_channel_close_regression_test,
    synthesize_keel_regression_test,
)
from scripts.obs_hunt.predictive_concurrency_hunter import _check_sat, _model, _query, hunt_concurrency
from scripts.obs_hunt.trace_ingest import (
    load_trace,
    normalize_flight_recorder,
    normalize_obsd,
    normalize_structured,
    validate_trace,
)


FIXTURES = Path(__file__).with_name("fixtures")
REPO_ROOT = Path(__file__).resolve().parents[2]
_WIRE_HEADER = struct.Struct("<IHHIIQII")
_RING_RECORD = struct.Struct("<QQQIIIHHQQQ")
_PRODUCER_RECORD_V1 = 0x1000


def _frame(opcode, status, payload):
    prefix = struct.pack("<IHHIIQI", 0x53424F4B, 1, opcode, len(payload), 0, 0, status)
    crc = zlib.crc32(prefix + bytes(4) + payload)
    return prefix + struct.pack("<I", crc) + payload


def _producer_record(mono_ns, task, generation, site, worker, kind, seq,
                     *, obj=0, obj_generation=0, request=0):
    return _RING_RECORD.pack(mono_ns, task, request, generation, site, worker,
                             kind, _PRODUCER_RECORD_V1, obj, obj_generation, seq)


def _native_record(mono_ns, task, generation, site, worker, kind):
    return _RING_RECORD.pack(mono_ns, task, 0, generation, site, worker, kind, 0, 0, 0, 0)


def _manifest(build_id):
    return _frame(1, 0, build_id.ljust(32, b"\0") + bytes(28 * 8))


def _poll(records, dropped=0, status=1):
    return _frame(7, status, struct.pack("<II", len(records), dropped) + b"".join(records))


def _flight_recorder_capture(times=None):
    times = times or {}
    first = [
        _producer_record(times.get("submit1", 103), 7, 1, 24, 0, 0x106, 5,
                         obj=619, obj_generation=1, request=700),
        _producer_record(times.get("complete1", 108), 7, 1, 27, 0, 0x107, 9,
                         obj=619, obj_generation=1, request=700),
        _producer_record(times.get("acquire", 112), 7, 1, 22, 0, 0x102, 12,
                         obj=400, obj_generation=1),
        _producer_record(times.get("release", 118), 7, 1, 23, 0, 0x103, 15,
                         obj=400, obj_generation=1),
    ]
    second = [
        _producer_record(times.get("submit2", 130), 7, 2, 24, 1, 0x106, 2,
                         obj=619, obj_generation=2, request=701),
        _producer_record(times.get("complete2", 140), 7, 2, 27, 1, 0x107, 6,
                         obj=619, obj_generation=2, request=701),
    ]
    return _manifest(b"track-a-flight") + _poll(first, dropped=1) + _poll(second, dropped=1)


def _keelc_candidates(env=None):
    env = os.environ if env is None else env
    candidates = []
    for name in ("KEELC_BIN", "RFC12_KEELC"):
        if env.get(name):
            candidates.append(Path(env[name]).expanduser())
    candidates.append(REPO_ROOT / "build" / "keelc")
    try:
        worktrees = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=False, timeout=5,
        )
        if worktrees.returncode == 0:
            for line in worktrees.stdout.splitlines():
                if line.startswith("worktree "):
                    candidates.append(Path(line[len("worktree "):]) / "build" / "keelc")
                    break
    except (OSError, subprocess.TimeoutExpired):
        pass
    found = shutil.which("keelc")
    if found:
        candidates.append(Path(found))
    return candidates


def resolve_keelc(env=None):
    env = os.environ if env is None else env
    candidates = _keelc_candidates(env)
    if env.get("KEELC_BIN") or env.get("RFC12_KEELC"):
        return candidates[0]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


KEELC = resolve_keelc()


def run_keel_test(source):
    if KEELC is None or not KEELC.is_file():
        searched = ", ".join(str(path) for path in _keelc_candidates())
        raise AssertionError(f"Keel compiler not found; searched: {searched}")
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "rfc12_regression_test.keel"
        path.write_text(source, encoding="utf-8")
        return subprocess.run(
            [str(KEELC), "test", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )


class TraceIngestTests(unittest.TestCase):
    def test_keelc_resolution_prefers_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            compiler = Path(tmpdir) / "keelc"
            compiler.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            compiler.chmod(0o755)
            self.assertEqual(resolve_keelc({"KEELC_BIN": str(compiler)}), compiler)
            self.assertEqual(resolve_keelc({"RFC12_KEELC": str(compiler)}), compiler)

    def test_obsd_causal_slice(self):
        trace = load_trace(FIXTURES / "obsd_trace.jsonl", "keel-obsd")
        validate_trace(trace)
        self.assertEqual(trace["producer_version"], "1")
        self.assertEqual(trace["build_id"], "4b" + "00" * 31)
        self.assertFalse(trace["complete"])
        events = {event["id"]: event for event in trace["events"]}
        complete = events["task:302@1/0"]
        self.assertEqual(complete["object"], "io:619@1")
        self.assertEqual(complete["peer"], "task:301@1/0")
        self.assertEqual(events[complete["peer"]]["object"], complete["object"])
        self.assertEqual(events["task:101@1/0"]["object"], "task:102@4")
        self.assertIsNone(events["task:101@1/0"]["peer"])
        self.assertIsNone(events["task:202@1/0"]["peer"])  # overlap, no synchronization
        self.assertIsNone(events["task:312@1/0"]["peer"])  # unmatched I/O sample
        self.assertEqual(events["task:211@1/1"]["source"],
                         {"site_id": 4, "worker": 0, "order": "missing"})
        self.assertTrue(all(event["source"]["order"] == "missing"
                            for event in trace["events"]))

    def test_obsd_cursor_and_partial_line(self):
        sample = json.loads((FIXTURES / "obsd_trace.jsonl").read_bytes())
        sample["status"] = "ok"
        sample["data"] = {"history_gap": False, "causal_edges": [], "correlated": []}
        sample["coverage"].update(dropped=0, missing=[], shard_epochs=[])
        self.assertFalse(normalize_obsd(json.dumps(sample).encode())["complete"])
        sample["cursor"] = "page-2"
        capture = json.dumps(sample).encode()
        self.assertFalse(normalize_obsd(capture)["complete"])
        self.assertFalse(normalize_obsd(capture + b'\n{"schem')["complete"])

    def test_obsd_lock_overlap_projection_is_never_complete(self):
        sample = json.loads((FIXTURES / "obsd_trace.jsonl").read_bytes())
        sample["status"] = "ok"
        sample["cursor"] = None
        sample["coverage"].update(dropped=0, missing=[], shard_epochs=[])
        sample["data"] = {
            "history_gap": False,
            "correlated": [],
            "causal_edges": [{
                "kind": "lock_overlap", "lock_id": 400, "lock_generation": 1,
                "from": {"entity_id": 201, "generation": 1, "mono_ns": 105,
                         "site_id": 4, "worker": 0, "event_kind": 258},
                "to": {"entity_id": 202, "generation": 1, "mono_ns": 110,
                       "site_id": 4, "worker": 0, "event_kind": 260},
            }],
        }
        trace = normalize_obsd(json.dumps(sample).encode())
        self.assertFalse(trace["complete"])
        report, = hunt_concurrency(trace)
        self.assertEqual(report["result"]["status"], "unknown")
        self.assertIn("capture_incomplete",
                      {gap["code"] for gap in report["result"]["evidence"]["gaps"]})

    def test_obsd_timestamps_do_not_create_task_sequence(self):
        sample = json.loads((FIXTURES / "obsd_trace.jsonl").read_bytes())
        sample["status"] = "ok"
        sample["cursor"] = None
        sample["coverage"].update(dropped=0, missing=[], shard_epochs=[])
        sample["data"] = {
            "history_gap": False,
            "causal_edges": [],
            "correlated": [
                {"entity_id": 211, "generation": 1, "mono_ns": 100,
                 "site_id": 4, "worker": 0, "event_kind": 258},
                {"entity_id": 211, "generation": 1, "mono_ns": 200,
                 "site_id": 4, "worker": 0, "event_kind": 259},
            ],
        }
        first = normalize_obsd(json.dumps(sample).encode())
        sample["data"]["correlated"][0]["mono_ns"] = 300
        sample["data"]["correlated"][1]["mono_ns"] = 50
        second = normalize_obsd(json.dumps(sample).encode())
        self.assertEqual(second, first)
        self.assertFalse(first["complete"])
        self.assertTrue(all(event["source"]["order"] == "missing"
                            for event in first["events"]))
        report, = hunt_concurrency(first)
        self.assertIn("missing_task_seq",
                      {gap["code"] for gap in report["result"]["evidence"]["gaps"]})

    def test_obsd_missing_lifetime_is_incomplete(self):
        sample = json.loads((FIXTURES / "obsd_trace.jsonl").read_bytes())
        sample["status"] = "ok"
        sample["coverage"].update(dropped=0, missing=[], shard_epochs=[])
        sample["data"] = {
            "history_gap": False,
            "correlated": [],
            "causal_edges": [{
                "kind": "lock_overlap", "lock_id": 400, "lock_generation": 0,
                "from": {"entity_id": 201, "generation": 1, "mono_ns": 105,
                         "site_id": 4, "worker": 0, "event_kind": 258},
                "to": {"entity_id": 202, "generation": 1, "mono_ns": 110,
                       "site_id": 4, "worker": 0, "event_kind": 260},
            }],
        }
        trace = normalize_obsd(json.dumps(sample).encode())
        self.assertFalse(trace["complete"])
        self.assertTrue(all(event["object"] is None for event in trace["events"]))

        sample["data"]["causal_edges"] = [{
            "kind": "task_handoff",
            "from": {"entity_id": 101, "generation": 1, "mono_ns": 104,
                     "site_id": 4, "worker": 0, "event_kind": 256},
            "to": {"entity_id": 102, "generation": 0},
        }]
        trace = normalize_obsd(json.dumps(sample).encode())
        self.assertFalse(trace["complete"])
        self.assertIsNone(trace["events"][0]["object"])

    def test_native_poll_ring(self):
        path = FIXTURES / "flight_recorder.capture"
        self.assertEqual(path.read_bytes(), _flight_recorder_capture())
        trace = load_trace(path, "rt_obs_stub")
        validate_trace(trace)
        self.assertEqual(trace["build_id"], b"track-a-flight".ljust(32, b"\0").hex())
        self.assertEqual(trace["producer_version"], "1")
        self.assertFalse(trace["complete"])
        events = {event["id"]: event for event in trace["events"]}
        self.assertEqual(list(events), [
            "task:7@1/5", "task:7@1/9", "task:7@1/12", "task:7@1/15",
            "task:7@2/2", "task:7@2/6",
        ])
        self.assertEqual(events["task:7@1/5"]["kind"], "io_submit")
        self.assertEqual(events["task:7@1/5"]["object"], "io:619@1")
        self.assertEqual(events["task:7@1/9"]["object"], "io:619@1")
        self.assertEqual(events["task:7@1/9"]["peer"], "task:7@1/5")
        self.assertEqual(events["task:7@2/2"]["object"], "io:619@2")
        self.assertEqual(events["task:7@2/6"]["object"], "io:619@2")
        self.assertEqual(events["task:7@2/6"]["peer"], "task:7@2/2")
        self.assertEqual(events["task:7@1/12"]["object"], "lock:400@1")
        self.assertEqual(events["task:7@1/15"]["object"], "lock:400@1")
        self.assertTrue(all(event["source"]["order"] == "producer"
                            for event in trace["events"]))

        reordered_times = _flight_recorder_capture({
            "submit1": 999, "complete1": 50, "acquire": 800, "release": 40,
            "submit2": 900, "complete2": 10,
        })
        self.assertEqual(normalize_flight_recorder(reordered_times), trace)

        capture = path.read_bytes()
        self.assertEqual(normalize_flight_recorder(capture[:-1])["events"],
                         trace["events"][:4])
        with self.assertRaisesRegex(ValueError, "CRC"):
            normalize_flight_recorder(capture[:-1] + bytes([capture[-1] ^ 1]))

    def test_native_migrated_task_without_sequence_is_inconclusive(self):
        captured = (
            _manifest(b"track-a-flight")
            + _poll([_native_record(100, 9, 1, 13, 0, 13)])
            + _poll([_native_record(200, 9, 1, 13, 1, 13)])
        )
        trace = normalize_flight_recorder(captured)
        self.assertFalse(trace["complete"])
        self.assertEqual([event["seq"] for event in trace["events"]], [0, 1])
        self.assertTrue(all(event["source"]["order"] == "missing"
                            for event in trace["events"]))
        report, = hunt_concurrency(trace)
        gaps = {gap["code"] for gap in report["result"]["evidence"]["gaps"]}
        self.assertIn("missing_task_seq", gaps)

    def test_reserved_semantic_poll_ring_decodes_object_and_peer(self):
        submit = _RING_RECORD.pack(100, 7, 700, 1, 24, 0, 0x106, 0, 619, 1, 0)
        complete = _RING_RECORD.pack(110, 7, 700, 1, 27, 0, 0x107, 0, 619, 1, 0)
        trace = normalize_flight_recorder(
            _manifest(b"track-a-flight") + _poll([submit, complete]))
        events = trace["events"]
        self.assertEqual([event["object"] for event in events], ["io:619@1", "io:619@1"])
        self.assertEqual(events[1]["peer"], events[0]["id"])
        self.assertTrue(all(event["source"]["order"] == "fifo" for event in events))

    def test_structured_logger(self):
        path = FIXTURES / "structured_trace.jsonl"
        trace = load_trace(path, "std.obs.Logger")
        validate_trace(trace)
        self.assertEqual(trace["build_id"], "track-a-structured")
        self.assertTrue(trace["complete"])
        events = {event["id"]: event for event in trace["events"]}
        self.assertEqual(events["recv"]["peer"], "send")
        self.assertEqual(events["recv"]["object"], "channel:7@1")
        self.assertEqual(events["reuse"]["object"], "channel:7@2")
        self.assertLess(events["recv"]["seq"], events["close"]["seq"])

        capture = path.read_bytes()
        self.assertFalse(normalize_structured(capture[:-10])["complete"])
        dangling = normalize_structured(capture.replace(b'"peer":"send"', b'"peer":"lost"'))
        self.assertFalse(dangling["complete"])
        self.assertIsNone(next(e for e in dangling["events"] if e["id"] == "recv")["peer"])
        self_peer = normalize_structured(capture.replace(b'"peer":"send"', b'"peer":"recv"'))
        self.assertFalse(self_peer["complete"])
        self.assertIsNone(next(e for e in self_peer["events"] if e["id"] == "recv")["peer"])

    def test_invalid_trace_identity_and_version(self):
        trace = load_trace(FIXTURES / "structured_trace.jsonl", "std.obs.Logger")
        trace["events"].append(dict(trace["events"][0], id="other"))
        with self.assertRaisesRegex(ValueError, "sequence"):
            validate_trace(trace)
        trace["version"] = 2
        with self.assertRaisesRegex(ValueError, "header"):
            validate_trace(trace)


class InvariantCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fields = [
            FieldSpec("buf_len", SemanticDim.INDEX_LEN, "in"),
            FieldSpec("cursor_idx", SemanticDim.INDEX_LEN, "out"),
            FieldSpec("user_id", SemanticDim.OPAQUE_ID, "in"),
        ]
        self.samples = [
            {"in": {"buf_len": length, "user_id": 42}, "out": {"cursor_idx": length - 1}}
            for length in range(2, 5)
        ]
        self.miner = DynamicInvariantMiner(min_support=3)
        self.candidates = self.miner.mine_candidates(
            self.fields, self.samples, build_id="test-build", event_ids=["a", "b", "c"])

    def test_observations_are_trace_scoped_vcs(self):
        self.assertEqual(len(self.candidates), 2)
        for vc in self.candidates:
            self.assertEqual(json.loads(json.dumps(vc)), vc)
            self.assertEqual(vc["scope"], "trace")
            self.assertEqual(vc["origin"]["basis"], "observation")
            self.assertEqual(vc["origin"]["event_ids"], ["a", "b", "c"])
            self.assertEqual(vc["bound"], {"max_events": 3})
            self.assertEqual({p["basis"] for p in vc["premises"]}, {"observation"})
            self.assertNotIn("in.user_id", vc["symbols"])
            self.assertNotEqual(vc["premises"][0]["expr"], vc["goal"])
        observed_range = next(vc for vc in self.candidates if "observed_range" in vc["id"])
        self.assertEqual(observed_range["goal"],
                         ["and", ["le", ["int", "2"], ["v", "in.buf_len"]],
                          ["le", ["v", "in.buf_len"], ["int", "4"]]])

    def test_establishment_keeps_only_independent_program_premises(self):
        candidate = next(vc for vc in self.candidates if "index_safe" in vc["id"])
        boundary = ["eq", ["v", "out.cursor_idx"], ["v", "in.buf_len"]]
        compiler = {
            "version": 1, "id": "index", "scope": "program", "profile": "QF_LIA",
            "origin": {"build_id": "test-build", "input_digest": "compiler-digest",
                       "operation_ids": ["index:bb1"]},
            "symbols": {"in.buf_len": "Int", "out.cursor_idx": "Int"}, "bound": None,
            "premises": [{"id": "boundary", "basis": "path", "ref": "index:bb1", "expr": boundary}],
            "goal": ["bool", True],
        }
        vc = establishment_vc(candidate, compiler)
        self.assertEqual(vc["goal"], candidate["goal"])
        self.assertEqual(vc["origin"], compiler["origin"])
        self.assertEqual(vc["premises"], compiler["premises"])
        self.assertNotIn("sample", vc["symbols"])
        evidence = {"queries": [], "transcript": []}
        query, names = _query(vc, negate_goal=True)
        self.assertEqual(_check_sat(query, 2000, evidence), "sat")
        countermodel = _model(query, names, 2000, evidence)
        self.assertEqual(countermodel["in.buf_len"], countermodel["out.cursor_idx"])
        observed_range = next(vc for vc in self.candidates if "observed_range" in vc["id"])
        above_observed = ["eq", ["v", "in.buf_len"], ["int", "5"]]
        vc = establishment_vc(observed_range, dict(compiler, premises=[
            dict(compiler["premises"][0], expr=above_observed),
        ]))
        query, names = _query(vc, negate_goal=True)
        self.assertEqual(_check_sat(query, 2000, evidence), "sat")
        self.assertEqual(_model(query, names, 2000, evidence)["in.buf_len"], 5)
        mined, = self.miner.mine_postconditions(self.fields, self.samples)
        self.assertFalse(mined.check_fn({"buf_len": 4}, {"cursor_idx": 4}))
        with self.assertRaisesRegex(ValueError, "assume"):
            establishment_vc(candidate, dict(compiler, premises=candidate["premises"]))
        with self.assertRaisesRegex(ValueError, "assume"):
            premise = dict(compiler["premises"][0], expr=candidate["goal"])
            establishment_vc(candidate, dict(compiler, premises=[premise]))
        with self.assertRaisesRegex(ValueError, "assume"):
            premise = dict(compiler["premises"][0], expr=[
                "and", ["bool", True], candidate["goal"],
            ])
            establishment_vc(candidate, dict(compiler, premises=[premise]))
        with self.assertRaisesRegex(ValueError, "assume"):
            candidate_with_goal_premise = dict(candidate, premises=[
                dict(candidate["premises"][0], expr=["or", candidate["goal"], ["bool", False]]),
            ])
            establishment_vc(candidate_with_goal_premise, compiler)
        with self.assertRaisesRegex(ValueError, "symbol sorts"):
            establishment_vc(candidate, dict(compiler, symbols={}))

    def test_generated_keel_regressions_are_runnable(self):
        generated = (
            "package rfc12.generated_regression\n\n"
            "struct Pair { total: i64 }\n\n"
            "fn settle(left: i64, right: i64) -> Pair {\n"
            "    return Pair { total: left + right }\n"
            "}\n\n"
            + synthesize_keel_regression_test(
                "settle", {"left": 20, "right": 22}, ["res.total == 42"])
        )
        run = run_keel_test(generated)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[PASS] hunt regression", run.stdout)

    def test_synthetic_channel_close_regression_is_runnable(self):
        channel = "channel:7@1"
        capture = trace(
            event("send", "sender", 0, "channel_send", channel),
            event("close", "closer", 0, "channel_close", channel),
        )
        result, = [report["result"] for report in hunt_concurrency(capture)]
        self.assertEqual(result["status"], "witness")
        self.assertEqual(result["reason"], "close_before_send")
        witness = result["evidence"]["witness"]
        self.assertEqual([event["id"] for event in witness["events"]], ["close", "send"])
        source = synthesize_channel_close_regression_test(witness, payload=-7)
        self.assertLess(source.index("channel.close()"), source.index("let sent"))
        self.assertIn("Err(SyncErr.Closed) => 1", source)
        run = run_keel_test(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[PASS] channel close witness preserves", run.stdout)

    def test_channel_regression_rejects_a_non_witness_order(self):
        with self.assertRaisesRegex(ValueError, "exactly"):
            synthesize_channel_close_regression_test(
                "send", "close", witness_order=["send", "send"])


def event(event_id, task, seq, kind, obj=None, peer=None):
    return {"id": event_id, "task": task, "seq": seq, "kind": kind,
            "object": obj, "peer": peer, "source": None}


def trace(*events, complete=True):
    return {"version": 1, "producer": "synthetic", "producer_version": "1",
            "build_id": "test-build", "complete": complete, "events": list(events)}


class ConcurrencyTests(unittest.TestCase):
    def test_legacy_predictive_deadlock_demo_is_compatible(self):
        from scripts.obs_hunt.run_all_demos import run_suite_2_predictive_deadlock
        with redirect_stdout(io.StringIO()) as output:
            run_suite_2_predictive_deadlock()
        self.assertIn("PREDICTED DEADLOCK FOUND", output.getvalue())
        self.assertIn("UNSAT (0 false positives)", output.getvalue())

    def test_timestamp_permutation_and_matching_channel_receive(self):
        path = FIXTURES / "structured_trace.jsonl"
        original = load_trace(path, "std.obs.Logger")
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        events = rows[1:-1]
        for row, time in zip(events, [250, 5, 10, 300]):
            row["fields"]["mono_ns"] = time
        permuted = normalize_structured(b"\n".join(json.dumps(row).encode()
                                                    for row in [rows[0], *reversed(events), rows[-1]]))
        expected, = hunt_concurrency(original)
        actual, = hunt_concurrency(permuted)
        self.assertEqual(actual, expected)
        self.assertEqual(actual["result"]["status"], "no_witness_within_bound")

    def test_one_sync_edge_controls_channel_witness(self):
        channel = "channel:7@1"
        send = event("send", "sender", 0, "channel_send", channel)
        sync = event("sync", "closer", 0, "sync", peer="send")
        close = event("close", "closer", 1, "channel_close", channel)
        unrelated = event("unrelated", "other", 0, "note")
        ordered, = hunt_concurrency(trace(send, sync, close, unrelated))
        self.assertEqual(ordered["result"]["status"], "no_witness_within_bound")
        self.assertIn("negated_goal", ordered["result"]["evidence"]["unsat_core"])
        unordered, = hunt_concurrency(trace(send, dict(sync, peer=None), close, unrelated))
        vc, result = unordered["vc"], unordered["result"]
        self.assertEqual(result["vc_id"], vc["id"])
        self.assertEqual(result["status"], "witness")
        self.assertEqual(result["reason"], "close_before_send")
        self.assertEqual(vc["scope"], "trace")
        self.assertEqual(vc["profile"], "QF_LIA")
        self.assertGreaterEqual(vc["bound"]["max_events"], 4)
        evidence = result["evidence"]
        self.assertTrue(all("(set-logic QF_LIA)" in query for query in evidence["queries"]))
        self.assertTrue(any("(get-value" in query for query in evidence["queries"]))
        self.assertEqual(set(evidence["model"]), set(vc["symbols"]))
        self.assertEqual([e["id"] for e in evidence["witness"]["events"]], ["sync", "close", "send"])
        self.assertEqual(evidence["witness"]["choices"]["send_outcomes"], {"send": "closed"})
        self.assertTrue(evidence["witness"]["replay"]["validated"])

    def test_conflicting_unordered_accesses_and_handle_reuse(self):
        first = event("write", "a", 0, "write", "handle:9@1")
        second = event("read", "b", 0, "read", "handle:9@1")
        report, = hunt_concurrency(trace(first, second))
        self.assertEqual(report["result"]["reason"], "unordered_conflict_candidate")
        self.assertEqual(report["result"]["status"], "witness")
        report, = hunt_concurrency(trace(first, dict(second, peer="write")))
        self.assertEqual(report["result"]["status"], "no_witness_within_bound")
        report, = hunt_concurrency(trace(first, dict(second, object="handle:9@2")))
        self.assertEqual(report["result"]["status"], "no_witness_within_bound")
        self.assertNotIn("candidate", report["result"]["evidence"])

    def test_shared_mutex_prevents_race_witness(self):
        lock, obj = "lock:G@1", "handle:9@1"
        records = [
            event("a1", "a", 0, "lock_acquire", lock),
            event("w", "a", 1, "write", obj),
            event("a2", "a", 2, "lock_release", lock),
            event("b1", "b", 0, "lock_acquire", lock),
            event("r", "b", 1, "read", obj),
            event("b2", "b", 2, "lock_release", lock),
        ]
        report, = hunt_concurrency(trace(*records))
        self.assertEqual(report["result"]["status"], "no_witness_within_bound")

    def test_lock_order_cycle_alone_is_a_candidate(self):
        a, b = "lock:A@1", "lock:B@1"
        records = [
            event("a1", "a", 0, "lock_acquire", a),
            event("a2", "a", 1, "lock_acquire", b),
            event("a3", "a", 2, "lock_release", b),
            event("a4", "a", 3, "lock_release", a),
            event("b1", "b", 0, "lock_acquire", b),
            event("b2", "b", 1, "lock_acquire", a),
            event("b3", "b", 2, "lock_release", a),
            event("b4", "b", 3, "lock_release", b),
        ]
        report, = hunt_concurrency(trace(*records))
        result = report["result"]
        self.assertEqual(result["reason"], "lock_order_cycle_candidate")
        self.assertEqual(result["status"], "unknown")
        self.assertNotIn("witness", result["evidence"])

    def test_reachable_blocked_state_and_common_gate_control(self):
        a, b, gate = "lock:A@1", "lock:B@1", "lock:G@1"
        records = [
            event("a1", "a", 1, "lock_acquire", a),
            event("a2", "a", 2, "lock_request", b),
            event("a3", "a", 3, "lock_acquire", b),
            event("a4", "a", 4, "lock_release", b),
            event("a5", "a", 5, "lock_release", a),
            event("b1", "b", 1, "lock_acquire", b),
            event("b2", "b", 2, "lock_request", a),
            event("b3", "b", 3, "lock_acquire", a),
            event("b4", "b", 4, "lock_release", a),
            event("b5", "b", 5, "lock_release", b),
        ]
        result, = [report["result"] for report in hunt_concurrency(trace(*records))]
        self.assertEqual(result["reason"], "reachable_blocked_state")
        self.assertEqual(result["status"], "witness")
        witness = result["evidence"]["witness"]
        self.assertEqual(witness["choices"]["blocked_tasks"], {"a": "b", "b": "a"})
        self.assertEqual({e["id"] for e in witness["events"]}, {"a1", "a2", "b1", "b2"})
        self.assertIn(["a1", "b2"], witness["edges"])
        gates = [event(f"{task}{seq}", task, seq, kind, gate)
                 for task in ("a", "b") for seq, kind in [(0, "lock_acquire"), (6, "lock_release")]]
        result, = [report["result"] for report in hunt_concurrency(trace(*records, *gates))]
        self.assertEqual(result["status"], "no_witness_within_bound")

    def test_three_task_wait_cycle(self):
        locks = ["lock:A@1", "lock:B@1", "lock:C@1"]
        records = []
        for current, wanted in zip(locks, locks[1:] + locks[:1]):
            records.extend([event(current, current, 0, "lock_acquire", current),
                            event(f"wait:{current}", current, 1, "lock_wait_begin", wanted)])
        report, = hunt_concurrency(trace(*records))
        self.assertEqual(report["result"]["status"], "witness")
        self.assertEqual(report["result"]["evidence"]["witness"]["choices"]["blocked_tasks"],
                         dict(zip(locks, locks[1:] + locks[:1])))

    def test_same_task_lock_request_is_a_self_deadlock(self):
        lock = "lock:L@1"
        records = [
            event("acquire", "a", 0, "lock_acquire", lock),
            event("request", "a", 1, "lock_request", lock),
        ]
        report, = hunt_concurrency(trace(*records))
        result = report["result"]
        self.assertEqual(result["status"], "witness")
        self.assertEqual(result["reason"], "reachable_blocked_state")
        witness = result["evidence"]["witness"]
        self.assertEqual(witness["choices"]["blocked_tasks"], {"a": "a"})
        self.assertEqual([event["id"] for event in witness["events"]], ["acquire", "request"])
        self.assertIn(["acquire", "request"], witness["edges"])
        self.assertTrue(witness["replay"]["validated"])

    def test_missing_peer_loss_and_bound_are_inconclusive(self):
        channel = "channel:7@1"
        send = event("send", "a", 0, "channel_send", channel)
        close = event("close", "b", 1, "channel_close", channel)
        recv = event("recv", "b", 0, "channel_recv", channel)
        for capture, code in [
            (trace(send, recv, close), "missing_peer"),
            (trace(send, dict(recv, peer="absent"), close), "unresolved_peer"),
            (trace(send, close, complete=False), "capture_incomplete"),
        ]:
            with self.subTest(code=code):
                report, = hunt_concurrency(capture)
                result = report["result"]
                self.assertEqual(result["status"], "unknown")
                self.assertIn(code, {gap["code"] for gap in result["evidence"]["gaps"]})
                self.assertNotIn("model", result["evidence"])
        report, = hunt_concurrency(trace(send, close), max_events=1)
        self.assertEqual(report["result"]["reason"], "search_bound_exceeded")

    def test_cyclic_recorded_order_has_infeasible_premises(self):
        first = event("first", "a", 0, "sync", peer="second")
        second = event("second", "a", 1, "note")
        report, = hunt_concurrency(trace(first, second))
        self.assertEqual(report["result"]["status"], "infeasible")
