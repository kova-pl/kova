from __future__ import annotations

import unittest

from scripts.obs_hunt.vc_backends import (
    VCValidationError,
    aggregate_exit_code,
    loads_json_strict,
    validate_vc,
    validation_error_result,
)


def base_vc(**overrides):
    vc = {
        "version": 1,
        "id": "index_guard",
        "scope": "program",
        "profile": "QF_LIA",
        "origin": {
            "build_id": "test-build",
            "input_digest": "sha256:test",
            "operation_ids": ["op:index"],
        },
        "symbols": {"i": "Int", "len": "Int"},
        "premises": [
            {
                "id": "p0",
                "basis": "path",
                "ref": "op:index:guard",
                "expr": ["in_bounds", ["v", "i"], ["v", "len"]],
            }
        ],
        "goal": ["lt", ["v", "i"], ["v", "len"]],
        "bound": None,
    }
    vc.update(overrides)
    return vc


class VCSchemaTests(unittest.TestCase):
    def assert_invalid(self, vc, fragment):
        with self.assertRaises(VCValidationError) as ctx:
            validate_vc(vc)
        self.assertIn(fragment, str(ctx.exception))
        result = validation_error_result(vc, ctx.exception)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["version"], 1)

    def test_accepts_typed_program_vc(self):
        checked = validate_vc(base_vc())
        self.assertEqual(checked.scope, "program")
        self.assertEqual(checked.symbols, {"i": "Int", "len": "Int"})
        self.assertEqual(checked.premises[0].id, "p0")

    def test_rejects_duplicate_premise_ids(self):
        vc = base_vc()
        vc["premises"].append(dict(vc["premises"][0]))
        self.assert_invalid(vc, "duplicate premise id")

    def test_rejects_observation_in_program_scope(self):
        vc = base_vc()
        vc["premises"][0]["basis"] = "observation"
        self.assert_invalid(vc, "observation premises")

    def test_rejects_program_bound(self):
        self.assert_invalid(base_vc(bound={"max_steps": 1}), "bound to be null")

    def test_requires_explicit_trace_bound(self):
        vc = base_vc(
            scope="trace",
            bound=None,
            premises=[
                {
                    "id": "p0",
                    "basis": "observation",
                    "ref": "event:1",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                }
            ],
        )
        self.assert_invalid(vc, "trace-scope VCV1 requires")

    def test_rejects_sort_mismatch(self):
        vc = base_vc(symbols={"flag": "Bool"})
        vc["premises"] = []
        vc["goal"] = ["lt", ["v", "flag"], ["int", "1"]]
        self.assert_invalid(vc, "requires Int operands")

    def test_rejects_unknown_operator(self):
        vc = base_vc(goal=["xor", ["bool", True], ["bool", False]])
        self.assert_invalid(vc, "unknown operator")

    def test_rejects_unresolved_symbol(self):
        vc = base_vc(goal=["lt", ["v", "j"], ["int", "1"]])
        self.assert_invalid(vc, "unresolved symbol")

    def test_rejects_duplicate_json_symbol_key(self):
        with self.assertRaises(VCValidationError):
            loads_json_strict('{"symbols":{"i":"Int","i":"Bool"}}')

    def test_rejects_proved_without_dependency(self):
        vc = base_vc()
        vc["premises"][0]["basis"] = "proved"
        vc["premises"][0]["ref"] = ""
        self.assert_invalid(vc, "validated dependency")

    def test_batch_precedence(self):
        statuses = [
            {"status": "proved"},
            {"status": "infeasible"},
            {"status": "countermodel"},
        ]
        self.assertEqual(aggregate_exit_code(statuses), 1)
        statuses.append({"status": "error"})
        self.assertEqual(aggregate_exit_code(statuses), 3)


if __name__ == "__main__":
    unittest.main()
