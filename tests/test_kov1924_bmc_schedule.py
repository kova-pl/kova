import json
from pathlib import Path
import unittest

from tools.fv_verify.bmc_schedule import Schedule


class ScheduleTests(unittest.TestCase):
    def test_split_atomic_boundaries(self):
        path = Path(__file__).parent / "fixtures/bmc_model/two_step_update.json"
        graph = json.loads(path.read_text(encoding="utf-8"))
        graph["actors"].append({"id": "reader"})
        graph["actions"][0]["actor"] = "reader"
        graph["safety_goals"][0]["holds_in"].remove("middle")
        schedule = Schedule(graph, deadlock=True)
        self.assertEqual(schedule.targets, {"ordered": {"middle"}, "deadlock": set()})
        self.assertEqual(schedule.step(0).count("(= a0 "), 2)
        graph["actions"].pop(0)
        graph["source_map"].clear()
        self.assertEqual(Schedule(graph, deadlock=True).targets["deadlock"], {"middle"})
        graph["actions"][0].update(to="done", frame=[])
        self.assertNotIn("middle", [a["to"] for a in Schedule(graph).actions])
