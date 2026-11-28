from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from scripts.obs_hunt.vc_backends import (
    VCValidationError,
    aggregate_exit_code,
    check_vc,
    emit_smtlib2,
    emit_why3,
    loads_json_strict,
    result_exit_code,
    run_z3,
    validate_vc,
    validation_error_result,
)

Z3_PATH = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")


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

    def test_prelude_adds_rfc12_bounds_without_losing_interfaces(self):
        prelude = (
            Path(__file__).resolve().parents[2]
            / "std"
            / "verify"
            / "keel_prelude.mlw"
        ).read_text(encoding="utf-8")
        self.assertIn("module KeelPrelude", prelude)
        self.assertIn("val slice_get", prelude)
        self.assertIn("val slot_remove", prelude)
        self.assertIn("module Rfc12Bounds", prelude)
        self.assertIn("predicate in_bounds (i len: int)", prelude)
        self.assertIn("predicate in_slice (lo hi len: int)", prelude)
        self.assertIn("0 <= i /\\ i < len", prelude)
        self.assertIn("0 <= lo /\\ lo <= hi /\\ hi <= len", prelude)

    def test_why3_emitter_binds_symbols_and_emits_implication(self):
        text = emit_why3(base_vc())
        self.assertTrue(text.startswith("(* RFC-0012 VCV1 Why3 goal:"))
        self.assertIn("module Rfc12Vc_index_guard", text)
        self.assertIn("use int.Int", text)
        self.assertIn("predicate in_bounds (i len: int)", text)
        self.assertIn("predicate in_slice (lo hi len: int)", text)
        self.assertIn("forall i: int, len: int.", text)
        self.assertIn("(in_bounds i len)", text)
        self.assertIn("->", text)
        self.assertIn("(i < len)", text)
        self.assertTrue(text.rstrip().endswith("end"))


@unittest.skipUnless(Path(Z3_PATH).is_file(), f"real Z3 CLI not found at {Z3_PATH}")
class Z3BackendTests(unittest.TestCase):
    def check(self, vc, **kwargs):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        result = check_vc(vc, tempdir.name, z3_path=Z3_PATH, **kwargs)
        return result, Path(tempdir.name)

    def test_emitter_has_frozen_qf_lia_contract(self):
        text = emit_smtlib2(base_vc(), include_goal_negation=True)
        self.assertIn("(set-option :print-success false)", text)
        self.assertIn("(set-option :produce-models true)", text)
        self.assertIn("(set-option :produce-unsat-cores true)", text)
        self.assertIn("(set-logic QF_LIA)", text)
        self.assertIn("(define-fun rfc12_in_bounds", text)
        self.assertIn("(define-fun rfc12_in_slice", text)
        self.assertIn(":named rfc12_premise_0", text)
        self.assertIn(":named rfc12_goal_negated", text)

    def test_proved_and_minimal_unsat_core(self):
        result, out = self.check(base_vc())
        self.assertEqual(result["status"], "proved")
        self.assertEqual(result["scope"], "program")
        self.assertEqual(result_exit_code(result["status"]), 0)
        core = result["evidence"]["unsat_core"]
        self.assertTrue(core["minimal"])
        self.assertEqual(core["premise_ids"], ["p0"])
        self.assertTrue(core["includes_negated_goal"])
        for check in core["deletion_checks"]:
            self.assertIn(check["status"], {"sat", "unsat"})
        manifest = out / result["evidence"]["manifest"]
        self.assertTrue(manifest.is_file())
        why3_goal = out / result["evidence"]["why3"]["path"]
        self.assertTrue(why3_goal.is_file())
        self.assertIn("goal vc_index_guard:", why3_goal.read_text(encoding="utf-8"))

    def test_countermodel_at_inclusive_upper_bound(self):
        vc = base_vc(
            id="i_equals_len",
            symbols={"i": "Int", "len": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "guard",
                    "expr": ["eq", ["v", "i"], ["v", "len"]],
                }
            ],
            goal=["in_bounds", ["v", "i"], ["v", "len"]],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "countermodel")
        self.assertEqual(result_exit_code(result["status"]), 1)
        model = result["evidence"]["model"]
        self.assertEqual(model["i"], model["len"])

    def test_countermodel_with_zero_length(self):
        vc = base_vc(
            id="len_zero",
            symbols={"i": "Int", "len": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "guard",
                    "expr": ["eq", ["v", "len"], ["int", "0"]],
                }
            ],
            goal=["eq", ["v", "i"], ["int", "1"]],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "countermodel")
        self.assertEqual(result["evidence"]["model"]["len"], 0)

    def test_countermodel_for_empty_slice_boundary(self):
        vc = base_vc(
            id="empty_slice_end",
            symbols={"lo": "Int", "hi": "Int", "len": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "empty-slice",
                    "expr": [
                        "and",
                        ["eq", ["v", "len"], ["int", "0"]],
                        ["and", ["eq", ["v", "lo"], ["v", "hi"]],
                         ["eq", ["v", "hi"], ["v", "len"]]],
                    ],
                }
            ],
            goal=["lt", ["v", "lo"], ["v", "hi"]],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "countermodel")
        model = result["evidence"]["model"]
        self.assertEqual((model["lo"], model["hi"], model["len"]), (0, 0, 0))

    def test_infeasible_premises_are_not_reported_as_proved(self):
        vc = base_vc(
            id="infeasible_premises",
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "lower",
                    "expr": ["lt", ["v", "i"], ["int", "0"]],
                },
                {
                    "id": "p1",
                    "basis": "path",
                    "ref": "upper",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                },
                {
                    "id": "p2",
                    "basis": "path",
                    "ref": "irrelevant",
                    "expr": ["eq", ["v", "i"], ["v", "i"]],
                },
            ],
            goal=["bool", True],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "infeasible")
        self.assertEqual(result_exit_code(result["status"]), 2)
        core = result["evidence"]["unsat_core"]
        self.assertTrue(core["minimal"])
        self.assertEqual(set(core["premise_ids"]), {"p0", "p1"})

        checked = validate_vc(vc)
        premise_indices = [
            index
            for index, premise in enumerate(checked.premises)
            if premise.id in core["premise_ids"]
        ]
        for removed in premise_indices:
            reduced = [index for index in premise_indices if index != removed]
            run = run_z3(
                emit_smtlib2(checked, premise_indices=reduced),
                z3_path=Z3_PATH,
                timeout=10,
            )
            self.assertEqual(run.status, "sat")

    def test_trace_unsat_is_no_witness_not_proved(self):
        vc = base_vc(
            id="trace_bound",
            scope="trace",
            bound={"max_events": 8},
            premises=[
                {
                    "id": "p0",
                    "basis": "observation",
                    "ref": "event:42",
                    "expr": ["le", ["v", "i"], ["v", "len"]],
                }
            ],
            goal=["le", ["v", "i"], ["v", "len"]],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "no_witness_within_bound")
        self.assertEqual(result_exit_code(result["status"]), 0)

    def test_polarity_inversion_negative_control(self):
        vc = base_vc(
            id="polarity_control",
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "nonnegative",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                }
            ],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "countermodel")
        self.assertGreaterEqual(result["evidence"]["model"]["i"], 0)

    def test_timeout_is_unknown_not_success(self):
        result, out = self.check(base_vc(id="timeout_case"), timeout=0.000001)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result_exit_code(result["status"]), 2)
        transcripts = list((out / "timeout_case").glob("*.transcript.json"))
        self.assertTrue(transcripts)
        payload = json.loads(transcripts[0].read_text(encoding="utf-8"))
        self.assertTrue(payload["timed_out"])

    def test_smt_error_after_sat_is_rejected(self):
        with tempfile.TemporaryDirectory() as tempdir:
            fake = Path(tempdir) / "z3"
            fake.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--version" ]; then\n'
                '  echo "Z3 fake 1.0"\n'
                "  exit 0\n"
                "fi\n"
                "cat >/dev/null\n"
                "printf 'sat\\n(error \"injected after sat\")\\n'\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            result = check_vc(
                base_vc(id="error_injection"),
                Path(tempdir) / "out",
                z3_path=str(fake),
            )
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result["status"], "proved")
        self.assertNotEqual(result["status"], "countermodel")


if __name__ == "__main__":
    unittest.main()
