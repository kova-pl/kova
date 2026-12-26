#!/usr/bin/env python3
"""Independent contract tests for the explicit BMC model schema."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.fv_verify import bmc_model as bmc

FIXTURES = ROOT / "tests" / "fixtures" / "bmc_model"


def read(name):
    return bmc.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ModelTests(unittest.TestCase):
    def test_counter_golden(self):
        model = read("counter.json")
        self.assertEqual(bmc.canonicalize(model), (FIXTURES / "counter.json").read_text(encoding="utf-8"))
        self.assertEqual(model["actions"][1]["to"], "s2")
        self.assertNotIn("s2", model["safety_goals"][0]["holds_in"])

    def test_two_step_golden(self):
        model = read("two_step_update.json")
        self.assertEqual(bmc.canonicalize(model), (FIXTURES / "two_step_update.json").read_text(encoding="utf-8"))
        self.assertEqual({a["id"]: a["frame"] for a in model["actions"]}, {"update_x": ["y"], "update_y": ["x"]})

    def test_negative_fixtures(self):
        for name, message in [("duplicate_id.json", "duplicate ID"), ("out_of_bounds.json", "out of bounds"),
                              ("missing_goal.json", "too few items"), ("liveness.json", "bounded_safety")]:
            with self.subTest(name=name), self.assertRaisesRegex(bmc.ValidationError, message):
                bmc.validate(read(name))

    def test_order_and_roundtrip(self):
        model = read("two_step_update.json")
        original = bmc.canonicalize(model)
        for value in model.values():
            if isinstance(value, list):
                value.reverse()
        for goal in model["safety_goals"]:
            goal["holds_in"].reverse()
        self.assertEqual(bmc.canonicalize(model), original)
        self.assertEqual(bmc.canonicalize(bmc.loads(original)), original)

    def test_unknown_version_fields_and_liveness(self):
        for change in (lambda m: m.update(schema="v2"), lambda m: m.update(liveness_goals=[]),
                       lambda m: m["safety_goals"][0].update(kind="liveness"),
                       lambda m: m["check"].update(disclaimer="proved")):
            model = read("counter.json")
            change(model)
            with self.subTest(model=model), self.assertRaises(bmc.ValidationError):
                bmc.validate(model)

    def test_incomplete_or_invalid_semantics(self):
        base = read("two_step_update.json")
        changes = [lambda m: m["actions"][0].update(frame=[]),
                   lambda m: m["actions"][0].update(actor="missing"),
                   lambda m: m["actions"][0].update(to="missing"),
                   lambda m: m["terminal"].append("start"),
                   lambda m: m["states"][0]["values"].pop("x"),
                   lambda m: m["variables"][0].update(min=9),
                   lambda m: m["safety_goals"][0]["holds_in"].append("missing"),
                   lambda m: m["source_map"][0].update(end_line=1),
                   lambda m: m["source_map"].append(copy.deepcopy(m["source_map"][0])),
                   lambda m: m["states"][0]["values"].update(x=True)]
        for change in changes:
            model = copy.deepcopy(base)
            change(model)
            with self.subTest(model=model), self.assertRaises(bmc.ValidationError):
                bmc.validate(model)

    def test_duplicate_keys_and_malformed(self):
        for data in ('{"a":1,"a":2}', '{"a":', '{"a":NaN}'):
            with self.subTest(data=data), self.assertRaises(bmc.ValidationError):
                bmc.loads(data)

    def test_cli_success_and_failure(self):
        cli = ROOT / "tools" / "fv_verify" / "bmc_model.py"
        good = subprocess.run([sys.executable, "-B", str(cli), str(FIXTURES / "counter.json")], capture_output=True)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(good.stdout, (FIXTURES / "counter.json").read_bytes())
        bad = subprocess.run([sys.executable, "-B", str(cli), str(FIXTURES / "liveness.json")], capture_output=True)
        self.assertEqual(bad.returncode, 1)
        self.assertIn(b"invalid BMC model", bad.stderr)
        self.assertEqual(bad.stdout, b"")


if __name__ == "__main__":
    unittest.main(verbosity=2)
