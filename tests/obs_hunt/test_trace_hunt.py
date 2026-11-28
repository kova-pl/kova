import json
from pathlib import Path
import unittest

from scripts.obs_hunt.invariant_templates import (
    DynamicInvariantMiner,
    FieldSpec,
    SemanticDim,
    establishment_vc,
)
from scripts.obs_hunt.trace_ingest import (
    load_trace,
    normalize_flight_recorder,
    normalize_obsd,
    normalize_structured,
    validate_trace,
)


FIXTURES = Path(__file__).with_name("fixtures")


class TraceIngestTests(unittest.TestCase):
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
        self.assertEqual(events["task:211@1/1"]["source"], "site:4")

    def test_obsd_cursor_and_partial_line(self):
        sample = json.loads((FIXTURES / "obsd_trace.jsonl").read_bytes())
        sample["status"] = "ok"
        sample["data"] = {"history_gap": False, "causal_edges": [], "correlated": []}
        sample["coverage"].update(dropped=0, missing=[], shard_epochs=[])
        self.assertTrue(normalize_obsd(json.dumps(sample).encode())["complete"])
        sample["cursor"] = "page-2"
        capture = json.dumps(sample).encode()
        self.assertFalse(normalize_obsd(capture)["complete"])
        self.assertFalse(normalize_obsd(capture + b'\n{"schem')["complete"])

    def test_native_poll_ring(self):
        path = FIXTURES / "flight_recorder.capture"
        trace = load_trace(path, "rt_obs_stub")
        validate_trace(trace)
        self.assertEqual(trace["build_id"], b"track-a-flight".ljust(32, b"\0").hex())
        self.assertEqual(trace["producer_version"], "1")
        self.assertFalse(trace["complete"])
        events = trace["events"]
        self.assertEqual([(e["task"], e["seq"]) for e in events],
                         [("task:7@1", 0), ("task:7@1", 1), ("task:7@2", 0), ("task:7@2", 1)])
        self.assertTrue(all(e["kind"] == "task_suspend" and e["source"] == "site:13"
                            and e["object"] is None and e["peer"] is None for e in events))
        capture = path.read_bytes()
        self.assertEqual(normalize_flight_recorder(capture[:-1])["events"], events[:2])
        with self.assertRaisesRegex(ValueError, "CRC"):
            normalize_flight_recorder(capture[:-1] + bytes([capture[-1] ^ 1]))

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
        mined, = self.miner.mine_postconditions(self.fields, self.samples)
        self.assertFalse(mined.check_fn({"buf_len": 4}, {"cursor_idx": 4}))
        with self.assertRaisesRegex(ValueError, "assume"):
            establishment_vc(candidate, dict(compiler, premises=candidate["premises"]))
        with self.assertRaisesRegex(ValueError, "assume"):
            premise = dict(compiler["premises"][0], expr=candidate["goal"])
            establishment_vc(candidate, dict(compiler, premises=[premise]))
