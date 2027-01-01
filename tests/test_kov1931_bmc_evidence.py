import copy
import unittest

from test_kov1929_bmc_solver import counter
from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_evidence import decode, validate_trace


class EvidenceTests(unittest.TestCase):
    def test_replay(self):
        graph = counter()
        graph["source_map"][0]["file"] = r"C:\private\counter.kova"
        schedule = Schedule(graph, {"increment0": {"token": 12345}})
        path = dict(states=[0, 1, 2], actions=[0, 1])
        trace = decode(schedule, "below_two", 2, path)
        self.assertNotIn("12345", str(trace))
        self.assertEqual(trace["steps"][0]["source"]["file"], "counter.kova")
        validate_trace(schedule, "below_two", 2, trace)
        for mutate in (lambda t: t["steps"].reverse(), lambda t: t["steps"][0].pop("actor"),
                       lambda t: t["states"].pop(), lambda t: t["bindings"].update(count=1),
                       lambda t: t["steps"][0].update(step=False)):
            bad = copy.deepcopy(trace)
            mutate(bad)
            with self.assertRaises(ValueError):
                validate_trace(schedule, "below_two", 2, bad)
        for bad in ({}, dict(path, actions=[1, 0]), dict(path, states=[0, 1, -1])):
            with self.assertRaises(ValueError):
                decode(schedule, "below_two", 2, bad)
        with self.assertRaises(ValueError):
            decode(schedule, "below_two", 1, dict(states=[0, 1], actions=[0]))
