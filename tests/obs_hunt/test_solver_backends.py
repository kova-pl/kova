from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.obs_hunt import proof_artifacts
from scripts.obs_hunt.vc_backends import (
    SolverOutputError,
    VCValidationError,
    aggregate_exit_code,
    check_vc,
    emit_smtlib2,
    emit_why3,
    loads_json_strict,
    parse_model,
    result_exit_code,
    run_z3,
    validate_vc,
    validation_error_result,
)

Z3_PATH = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")
REPO_ROOT = Path(__file__).resolve().parents[2]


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


def established_result(vc_id):
    return {
        "version": 1,
        "vc_id": vc_id,
        "scope": "program",
        "status": "proved",
        "reason": "test proof",
        "evidence": {
            "solver": {
                "binary": Z3_PATH, "version": "fixture",
                "options": ["-smt2", "-in"], "timeout_seconds": 10,
            },
            "feasibility": {"status": "sat"},
            "refutation": {"status": "unsat"},
            "unsat_core": {
                "assertions": ["rfc12_premise_0", "rfc12_goal_negated"],
                "premise_ids": ["p0"],
                "includes_negated_goal": True,
                "minimal": False,
                "deletion_checks": [],
            },
        },
    }


def write_executable(path, body):
    path.write_text(
        "#!/usr/bin/env python3\n" + body,
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _ensure_writable_tmpdir():
    try:
        with tempfile.TemporaryDirectory(prefix="rfc12-test-probe-"):
            return
    except OSError:
        pass

    for candidate in ("/tmp", "/var/tmp"):
        try:
            with tempfile.TemporaryDirectory(
                dir=candidate,
                prefix="rfc12-test-probe-",
            ):
                pass
        except OSError:
            continue
        os.environ["TMPDIR"] = candidate
        tempfile.tempdir = candidate
        return


_ensure_writable_tmpdir()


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

    def test_malformed_scope_produces_structured_error(self):
        for scope in ([], {}, 7, None):
            with self.subTest(scope=scope):
                vc = base_vc(scope=scope)
                self.assert_invalid(vc, "scope must be")

    def test_rejects_duplicate_json_symbol_key(self):
        with self.assertRaises(VCValidationError):
            loads_json_strict('{"symbols":{"i":"Int","i":"Bool"}}')

    def test_rejects_proved_without_dependency(self):
        vc = base_vc()
        vc["premises"][0]["basis"] = "proved"
        vc["premises"][0]["ref"] = ""
        self.assert_invalid(vc, "validated dependency")

    def test_rejects_unresolved_proved_dependency(self):
        goal = ["lt", ["v", "i"], ["v", "len"]]
        vc = base_vc(
            id="self_assuming_proof",
            premises=[
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "self_assuming_proof",
                    "expr": goal,
                }
            ],
            goal=goal,
        )
        self.assert_invalid(vc, "unresolved")
        result = check_vc(vc)
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result["status"], "proved")

    def test_rejects_cyclic_proved_dependency(self):
        goal = ["lt", ["v", "i"], ["v", "len"]]
        dependency = base_vc(
            id="dep_cycle",
            premises=[
                {
                    "id": "dep_self",
                    "basis": "proved",
                    "ref": "dep_cycle",
                    "expr": goal,
                }
            ],
            goal=goal,
        )
        consumer = base_vc(
            id="dep_consumer",
            premises=[
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "dep_cycle",
                    "expr": goal,
                }
            ],
            goal=goal,
        )
        registry = {
            "dep_cycle": {
                "vc": dependency,
                "result": established_result("dep_cycle"),
            }
        }
        with self.assertRaises(VCValidationError) as ctx:
            validate_vc(consumer, proof_registry=registry)
        self.assertIn("cyclic", str(ctx.exception))

    def test_proved_dependency_binds_exact_premise_and_context(self):
        goal = ["lt", ["v", "i"], ["v", "len"]]
        dependency = base_vc(id="proof_bound", goal=goal)
        result = established_result("proof_bound")
        registry = {
            "proof_bound": proof_artifacts.build_proof_artifact(
                dependency, result, prelude_digest="prelude", emitter_digest="emitter",
                solver=result["evidence"]["solver"],
            )
        }
        consumer = base_vc(
            id="dep_consumer_ok",
            premises=[
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "proof_bound",
                    "expr": goal,
                }
            ],
            goal=goal,
        )
        consumer["premises"].append({**dependency["premises"][0], "id": "guard"})
        checked = validate_vc(consumer, proof_registry=registry)
        self.assertEqual(checked.premises[0].ref, "proof_bound")

        mismatched = base_vc(
            id="dep_consumer_bad_goal",
            premises=[
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "proof_bound",
                    "expr": ["le", ["v", "i"], ["v", "len"]],
                }
            ],
            goal=goal,
        )
        with self.assertRaises(VCValidationError) as ctx:
            validate_vc(mismatched, proof_registry=registry)
        self.assertIn("exact premise", str(ctx.exception))

        different_origin = base_vc(id="proof_other_build", goal=goal)
        different_origin["origin"] = {
            **different_origin["origin"],
            "build_id": "other-build",
        }
        bad_registry = {
            "proof_other_build": {
                "vc": different_origin,
                "result": established_result("proof_other_build"),
            }
        }
        wrong_context = base_vc(
            id="dep_consumer_bad_context",
            premises=[
                {
                    "id": "p0",
                    "basis": "proved",
                    "ref": "proof_other_build",
                    "expr": goal,
                }
            ],
            goal=goal,
        )
        with self.assertRaises(VCValidationError) as ctx:
            validate_vc(wrong_context, proof_registry=bad_registry)
        self.assertIn("semantic origin", str(ctx.exception))

    def test_batch_precedence(self):
        self.assertEqual(
            aggregate_exit_code(
                [
                    {"status": "proved"},
                    {"status": "infeasible"},
                    {"status": "countermodel"},
                ]
            ),
            1,
        )
        self.assertEqual(
            aggregate_exit_code(
                [
                    {"status": "proved"},
                    {
                        "status": "error",
                        "evidence": {"kind": "validation"},
                    },
                    {"status": "unknown"},
                ]
            ),
            2,
        )
        self.assertEqual(
            aggregate_exit_code(
                [
                    {"status": "proved"},
                    {"status": "error", "evidence": {"kind": "solver"}},
                ]
            ),
            3,
        )
        self.assertEqual(aggregate_exit_code([]), 2)
        self.assertEqual(result_exit_code("unknown"), 3)
        self.assertEqual(
            result_exit_code(
                {"status": "error", "evidence": {"kind": "validation"}}
            ),
            2,
        )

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

    def test_why3_emitter_sanitizes_comment_delimiters(self):
        vc = base_vc(
            id="guard (* injected *) \nmodule Escape (* nested *)",
        )
        text = emit_why3(vc)
        self.assertEqual(text.count("(*"), 1)
        self.assertEqual(text.count("*)"), 1)
        first_line = text.splitlines()[0]
        self.assertTrue(first_line.startswith("(* RFC-0012"))
        self.assertTrue(first_line.endswith("*)"))
        self.assertIn("( * injected * )", first_line)
        self.assertNotIn("\n", first_line)

    def test_why3_emitter_quotes_unsafe_symbol_names(self):
        vc = base_vc(
            id="unsafe_symbols",
            symbols={"i": "Int", "len": "Int", "evil (* name *)": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["v", "len"]],
        )
        text = emit_why3(vc)
        self.assertNotIn("evil (*", text)
        self.assertIn("rfc12_symbol_2: int", text)
        self.assertEqual(text.count("(*"), 1)
        self.assertEqual(text.count("*)"), 1)


class SolverOutputParserTests(unittest.TestCase):
    def test_parse_model_rejects_oversized_integer_literals(self):
        digits = "9" * 5001
        for literal in (digits, f"(- {digits})"):
            with self.subTest(literal=literal[:8]):
                stdout = f"sat\n((define-fun i () Int {literal}))\n"
                with self.assertRaises(SolverOutputError) as raised:
                    parse_model(stdout, {"i": "i"})
                self.assertIn("Int model value", str(raised.exception))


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
        self.assertNotIn("(set-option :produce-unsat-cores true)", text)
        core_text = emit_smtlib2(
            base_vc(),
            include_goal_negation=True,
            request="get-unsat-core",
        )
        self.assertIn(
            "(set-option :produce-unsat-cores true)", core_text
        )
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

    def test_unknown_profile_is_unsupported_not_error(self):
        result, _ = self.check(base_vc(id="nia_profile", profile="QF_NIA"))
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(result_exit_code(result["status"]), 2)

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
                emit_smtlib2(
                    checked,
                    premise_indices=reduced,
                    include_goal_negation=False,
                ),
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
        vc["origin"]["complete"] = True
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "no_witness_within_bound")
        self.assertEqual(result_exit_code(result["status"]), 0)

    def test_trace_sat_is_witness_not_countermodel(self):
        vc = base_vc(
            id="trace_witness",
            scope="trace",
            bound={"max_events": 8},
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "observation",
                    "ref": "event:43",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                }
            ],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        vc["origin"]["complete"] = True
        result, _ = self.check(vc)
        self.assertEqual(result["status"], "witness")
        self.assertEqual(result_exit_code(result["status"]), 1)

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
        self.assertTrue(result["evidence"]["model_validation"]["valid"])
        self.assertTrue(
            result["evidence"]["model_validation"]["negated_goal"]
        )

    def test_timeout_is_unknown_not_success(self):
        result, out = self.check(base_vc(id="timeout_case"), timeout=0.000001)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result_exit_code(result["status"]), 3)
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


class SolverFailClosedTests(unittest.TestCase):
    def run_with_fake_z3(self, body, vc=None):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        fake = write_executable(root / "z3", body)
        result = check_vc(
            vc or base_vc(id="fail_closed"),
            root / "out",
            z3_path=str(fake),
        )
        return result, root

    def test_extra_response_text_never_proves(self):
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-unsat-core)" in data:
    print("unsat")
    print("(rfc12_premise_0 rfc12_goal_negated)")
elif "(assert (! (not " in data:
    print("unsat")
else:
    print("sat")
print("unexpected trailing response data")
"""
        )
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "proved")
        self.assertIn("malformed Z3 response", result["reason"])

    def test_unknown_unsat_core_label_fails_closed(self):
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-unsat-core)" in data:
    print("unsat")
    print("(bogus_label)")
elif "(assert (! (not " in data:
    print("unsat")
else:
    print("sat")
"""
        )
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "proved")
        self.assertIn("unknown assertion label", result["reason"])

    def test_oversized_model_integer_fails_closed(self):
        digits = "9" * 5001
        result, _ = self.run_with_fake_z3(
            f"""
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-model)" in data:
    print("sat")
    print("((define-fun i () Int {digits}))")
elif "(assert (! (not " in data:
    print("sat")
else:
    print("sat")
"""
        )
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "proved")
        self.assertNotEqual(result["status"], "countermodel")
        self.assertEqual(result_exit_code(result), 3)
        self.assertIn("malformed Z3 countermodel response", result["reason"])
        self.assertIn("Int model value", result["reason"])
        self.assertNotIn(digits, result["reason"])

    def test_oversized_unsat_core_index_fails_closed(self):
        index = "9" * 5001
        result, _ = self.run_with_fake_z3(
            f"""
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-unsat-core)" in data:
    print("unsat")
    print("(rfc12_premise_{index})")
else:
    print("unsat")
"""
        )
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "proved")
        self.assertEqual(result_exit_code(result), 3)
        self.assertIn("malformed Z3 unsat core", result["reason"])
        self.assertIn("unsat-core premise index", result["reason"])
        self.assertNotIn(index, result["reason"])

    def test_solver_crash_is_structured_error(self):
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

sys.stdin.read()
print("solver crashed", file=sys.stderr)
raise SystemExit(9)
"""
        )
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result["status"], "proved")
        self.assertIn("exited with status 9", result["reason"])

    def test_missing_z3_is_a_solver_failure(self):
        with tempfile.TemporaryDirectory() as tempdir:
            tools = {
                name: {
                    "name": name,
                    "path": None,
                    "available": False,
                    "version": None,
                }
                for name in ("z3", "why3", "cvc5", "alt-ergo")
            }
            result = check_vc(
                base_vc(id="missing_z3"),
                Path(tempdir) / "out",
                tools=tools,
            )
        self.assertEqual(result["status"], "error")
        self.assertIn("not installed", result["reason"])
        self.assertEqual(result_exit_code(result), 3)

    def test_unrecognized_stderr_fails_closed(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        fake = write_executable(
            root / "z3",
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

sys.stdin.read()
print("sat")
print("unexpected diagnostic", file=sys.stderr)
""",
        )
        run = run_z3("(check-sat)\n", z3_path=str(fake))
        self.assertEqual(run.status, "unknown")
        self.assertIn("stderr", run.reason)

    def test_countermodel_must_satisfy_premises_and_negate_goal(self):
        vc = base_vc(
            id="invalid_countermodel",
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "nonnegative",
                    "basis": "path",
                    "ref": "nonnegative",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                }
            ],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-model)" in data:
    print("sat")
    print("((define-fun i () Int (- 1)))")
elif "(assert (! (not " in data:
    print("sat")
else:
    print("sat")
""",
            vc=vc,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "countermodel")
        validation = result["evidence"]["model_validation"]
        self.assertFalse(validation["valid"])
        self.assertIn("violates premise", result["reason"])
        self.assertIn("satisfies the goal", result["reason"])

    def test_countermodel_rejects_unexpected_model_variables(self):
        vc = base_vc(
            id="extra_model_symbol",
            symbols={"i": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-model)" in data:
    print("sat")
    print("((define-fun i () Int 0) (define-fun injected () Int 1))")
elif "(assert (! (not " in data:
    print("sat")
else:
    print("sat")
""",
            vc=vc,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertIn("unexpected definition", result["reason"])

    def test_model_rejects_foreign_assertion_labels(self):
        vc = base_vc(
            id="foreign_assertion_label",
            symbols={"i": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        result, _ = self.run_with_fake_z3(
            """
import sys

if "--version" in sys.argv:
    print("Z3 fake wrapper 1.0")
    raise SystemExit(0)

data = sys.stdin.read()
if "(get-model)" in data:
    print("sat")
    print("((define-fun i () Int 0) (define-fun rfc12_premise_9 () Bool true))")
elif "(assert (! (not " in data:
    print("sat")
else:
    print("sat")
""",
            vc=vc,
        )
        self.assertEqual(result["status"], "unknown")
        self.assertIn("rfc12_premise_9", result["reason"])


@unittest.skipUnless(Path(Z3_PATH).is_file(), f"real Z3 CLI not found at {Z3_PATH}")
class SolverRunnerCLITests(unittest.TestCase):
    def run_cli(self, payload, *extra_args, env_extra=None, out=None):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        vc_path = root / "vc.json"
        vc_path.write_text(json.dumps(payload), encoding="utf-8")
        out = out or root / "out"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["RFC12_Z3"] = Z3_PATH
        if env_extra:
            env.update(env_extra)
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.obs_hunt.solver_runner",
                "--vc",
                str(vc_path),
                "--out",
                str(out),
                *extra_args,
            ],
            cwd=REPO_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        return completed, out

    def test_cli_usage_error_exits_two(self):
        with tempfile.TemporaryDirectory() as tempdir:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.obs_hunt.solver_runner",
                    "--out",
                    str(Path(tempdir) / "out"),
                ],
                cwd=REPO_ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)

    def test_single_vc_exit_codes(self):
        false_goal = base_vc(
            id="false_goal",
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
        infeasible = base_vc(
            id="infeasible_cli",
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "a",
                    "expr": ["lt", ["v", "i"], ["int", "0"]],
                },
                {
                    "id": "p1",
                    "basis": "path",
                    "ref": "b",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                },
            ],
            goal=["bool", True],
        )
        invalid = base_vc(
            id="invalid_cli",
            symbols={"flag": "Bool"},
            premises=[],
            goal=["lt", ["v", "flag"], ["int", "1"]],
        )

        cases = [
            (base_vc(), 0, "proved"),
            (false_goal, 1, "countermodel"),
            (infeasible, 2, "infeasible"),
            (invalid, 2, "error"),
        ]
        for vc, expected_exit, expected_status in cases:
            with self.subTest(vc_id=vc["id"]):
                completed, out = self.run_cli(vc)
                self.assertEqual(
                    completed.returncode,
                    expected_exit,
                    msg=completed.stderr,
                )
                result = json.loads(completed.stdout)
                self.assertEqual(result["status"], expected_status)
                self.assertTrue((out / "results.json").is_file())
                if expected_status != "error":
                    why3_goal = out / result["evidence"]["why3"]["path"]
                    text = why3_goal.read_text(encoding="utf-8")
                    self.assertIn("module Rfc12Vc_", text)
                    self.assertIn("goal vc_", text)

    def test_batch_precedence_and_individual_results(self):
        false_goal = base_vc(
            id="batch_false",
            symbols={"i": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        infeasible = base_vc(
            id="batch_infeasible",
            symbols={"i": "Int"},
            premises=[
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "a",
                    "expr": ["lt", ["v", "i"], ["int", "0"]],
                },
                {
                    "id": "p1",
                    "basis": "path",
                    "ref": "b",
                    "expr": ["le", ["int", "0"], ["v", "i"]],
                },
            ],
            goal=["bool", True],
        )
        completed, out = self.run_cli(
            [base_vc(id="batch_proved"), false_goal, infeasible]
        )
        self.assertEqual(completed.returncode, 1, msg=completed.stderr)
        results = json.loads(completed.stdout)
        self.assertEqual(
            [item["status"] for item in results],
            ["proved", "countermodel", "infeasible"],
        )
        persisted = json.loads((out / "results.json").read_text())
        self.assertEqual(len(persisted), 3)
        record_files = sorted((out / "records").glob("*.result.json"))
        self.assertEqual(len(record_files), 3)

    def test_batch_removes_prior_single_verdict_on_output_reuse(self):
        completed, out = self.run_cli(base_vc(), "--no-differential")
        self.assertEqual(completed.returncode, 0, msg=completed.stderr)
        self.assertEqual(json.loads((out / "result.json").read_text())["status"], "proved")
        completed, _ = self.run_cli(
            [base_vc(id="bad", goal=[]), base_vc(id="good")], "--no-differential", out=out
        )
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)
        self.assertFalse((out / "result.json").exists())
        results = json.loads((out / "results.json").read_text())
        self.assertEqual([r["status"] for r in results], ["error", "proved"])

    def test_batch_input_error_precedes_proof(self):
        completed, _ = self.run_cli(
            [
                base_vc(id="batch_ok"),
                base_vc(
                    id="batch_bad",
                    symbols={"flag": "Bool"},
                    premises=[],
                    goal=["not", ["int", "1"]],
                ),
            ]
        )
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)
        results = json.loads(completed.stdout)
        self.assertEqual(results[0]["status"], "proved")
        self.assertEqual(results[1]["status"], "error")

    def test_batch_counterexample_precedes_input_error(self):
        false_goal = base_vc(
            id="batch_counterexample",
            symbols={"i": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        invalid = base_vc(
            id="batch_invalid",
            symbols={"flag": "Bool"},
            premises=[],
            goal=["not", ["int", "1"]],
        )
        completed, _ = self.run_cli([invalid, false_goal])
        self.assertEqual(completed.returncode, 1, msg=completed.stderr)
        self.assertEqual(
            [item["status"] for item in json.loads(completed.stdout)],
            ["error", "countermodel"],
        )

    def test_malformed_scope_does_not_abort_mixed_batch(self):
        false_goal = base_vc(
            id="counterexample_before_bad_scope",
            symbols={"i": "Int"},
            premises=[],
            goal=["lt", ["v", "i"], ["int", "0"]],
        )
        bad_scope = base_vc(id="bad_scope")
        bad_scope["scope"] = []
        completed, out = self.run_cli([false_goal, bad_scope])
        self.assertEqual(completed.returncode, 1, msg=completed.stderr)
        results = json.loads(completed.stdout)
        self.assertEqual(
            [item["status"] for item in results],
            ["countermodel", "error"],
        )
        self.assertIn("scope must be", results[1]["reason"])
        self.assertEqual(
            len(list((out / "records").glob("*.result.json"))), 2
        )

        completed, _ = self.run_cli(bad_scope)
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "error")

    def test_batch_input_error_precedes_solver_failure(self):
        invalid = base_vc(
            id="batch_invalid_before_timeout",
            symbols={"flag": "Bool"},
            premises=[],
            goal=["not", ["int", "1"]],
        )
        completed, _ = self.run_cli(
            [invalid, base_vc(id="batch_timeout")],
            "--timeout",
            "0.000001",
        )
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)
        self.assertEqual(
            [item["status"] for item in json.loads(completed.stdout)],
            ["error", "unknown"],
        )

    def test_jsonl_and_file_list_batches(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(json.dumps(base_vc(id="first")), encoding="utf-8")
            second.write_text(
                json.dumps(base_vc(id="second")), encoding="utf-8"
            )
            file_list = root / "vcs.json"
            file_list.write_text(
                json.dumps(["first.json", "second.json"]),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["RFC12_Z3"] = Z3_PATH
            out = root / "out-list"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.obs_hunt.solver_runner",
                    "--vc",
                    str(file_list),
                    "--out",
                    str(out),
                ],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, msg=completed.stderr)
            self.assertEqual(len(json.loads(completed.stdout)), 2)

            jsonl = root / "batch.jsonl"
            jsonl.write_text(
                json.dumps(base_vc(id="jsonl_one"))
                + "\n"
                + json.dumps(base_vc(id="jsonl_two"))
                + "\n",
                encoding="utf-8",
            )
            out_jsonl = root / "out-jsonl"
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.obs_hunt.solver_runner",
                    "--vc",
                    str(jsonl),
                    "--out",
                    str(out_jsonl),
                ],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, msg=completed.stderr)
            self.assertEqual(len(json.loads(completed.stdout)), 2)

    def test_empty_batch_and_timeout_are_not_success(self):
        completed, out = self.run_cli([])
        self.assertEqual(completed.returncode, 2, msg=completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "error")
        self.assertTrue((out / "results.json").is_file())

        completed, _ = self.run_cli(
            base_vc(id="timeout_cli"), "--timeout", "0.000001"
        )
        self.assertEqual(completed.returncode, 3, msg=completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "unknown")

    def test_cvc5_disagreement_is_exit_three(self):
        with tempfile.TemporaryDirectory() as tempdir:
            fake = Path(tempdir) / "cvc5"
            fake.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "--version" ]; then\n'
                '  echo "cvc5 fake 1.0"\n'
                "  exit 0\n"
                "fi\n"
                "cat >/dev/null 2>/dev/null || true\n"
                "printf 'unsat\\n'\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            completed, out = self.run_cli(
                base_vc(id="differential_case"),
                "--differential",
                env_extra={"RFC12_CVC5": str(fake)},
            )
        self.assertEqual(completed.returncode, 3, msg=completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "error")
        self.assertIn("backend disagreement", result["reason"])
        artifact_result = json.loads(
            (out / result["evidence"]["result"]).read_text()
        )
        self.assertEqual(artifact_result, result)
        artifact_manifest = json.loads(
            (out / result["evidence"]["manifest"]).read_text()
        )
        self.assertEqual(artifact_manifest["status"], "error")
        self.assertEqual(artifact_manifest["result"], result["evidence"]["result"])

    def test_cvc5_malformed_response_fails_differential(self):
        with tempfile.TemporaryDirectory() as tempdir:
            fake = write_executable(
                Path(tempdir) / "cvc5",
                """
import sys

if "--version" in sys.argv:
    print("cvc5 fake 1.0")
    raise SystemExit(0)

query_path = sys.argv[-1]
status = "sat" if "feasibility" in query_path else "unsat"
print(status)
print("unexpected trailing response data")
""",
            )
            completed, _ = self.run_cli(
                base_vc(id="differential_malformed"),
                "--differential",
                env_extra={"RFC12_CVC5": str(fake)},
            )
        self.assertEqual(completed.returncode, 3, msg=completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result["status"], "proved")
        self.assertIn("backend disagreement", result["reason"])

    def test_explicit_differential_without_cvc5_is_unknown(self):
        completed, out = self.run_cli(
            base_vc(id="differential_unavailable"),
            "--differential",
            env_extra={"RFC12_CVC5": "/nonexistent/cvc5"},
        )
        self.assertEqual(completed.returncode, 3, msg=completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "proved")
        self.assertIn("cvc5 is unavailable", result["reason"])
        differential = result["evidence"]["differential"]
        self.assertFalse(differential["available"])
        self.assertEqual(differential["checks"], [])
        artifact_result = json.loads(
            (out / result["evidence"]["result"]).read_text()
        )
        self.assertEqual(artifact_result, result)


if __name__ == "__main__":
    unittest.main()
