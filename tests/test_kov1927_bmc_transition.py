import json
from pathlib import Path
import unittest

from tools.fv_verify.bmc_transition import Trap, arithmetic, compile_expr, lower

ROOT = Path(__file__).resolve().parent


def contracts():
    model = json.loads((ROOT / "fixtures/bmc_model/counter.json").read_text(encoding="utf-8"))
    span = model["source_map"].pop()
    del span["id"]
    model["actions"] = []
    return {"schema": "kova.bmc.contracts.v1", "model": model, "types": {"count": "i8"},
            "contracts": {"step": {"actor": "worker", "source": span,
                                   "inputs": {"n": ["i8", 0, 1]},
                                   "requires": ["const", "bool", True],
                                   "writes": {"count": ["add", ["old", "count"], ["input", "n"]]}}}}


class TransitionTests(unittest.TestCase):
    def test_oracle(self):
        path = ROOT / "cli/fixed-int-semantics/oracle-v1.json"
        for c in json.loads(path.read_text(encoding="utf-8"))["cases"]:
            op = c["operator"]
            x, y = (c["operands"][k] for k in ("lhs", "rhs"))
            with self.subTest(case=c["case_id"]):
                try:
                    if op.startswith("short_circuit"):
                        zero = ["const", "i8", 0]
                        bad = ["eq", ["div", ["const", "i8", 7], zero], zero]
                        _, evaluate = compile_expr([op.split("_")[-1], ["const", "bool", x == "true"], bad], {})
                        result = evaluate({})
                    else:
                        result = arithmetic(op, c["integer_type"], int(x), int(y) if y else None, c["operator_mode"])
                    kind = "value"
                except Trap as exc:
                    result, kind = str(exc), "failure"
                expected = c["expected_outcome"]
                self.assertEqual((kind, str(result).lower()), (expected["kind"], str(expected["value"]).lower()))

    def test_ground(self):
        graph, inputs = lower(contracts())
        self.assertEqual(len(graph["actions"]), 4)
        self.assertEqual(inputs["step#1"], {"n": 1})
        self.assertEqual(graph["actions"][0]["frame"], ["count"])
        for expr in (["ffi", "x"], ["alias", "x"], ["old", "missing"], ["const", "i8", 3]):
            doc = contracts()
            doc["contracts"]["step"]["writes"]["count"] = expr
            with self.assertRaises(ValueError):
                lower(doc)
