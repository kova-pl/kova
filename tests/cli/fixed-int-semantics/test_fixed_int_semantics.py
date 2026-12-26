#!/usr/bin/env python3
"""Validate the KOV-1925 fixed-integer oracle, fixtures, schema, and report."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
ORACLE = ROOT / "tests/cli/fixed-int-semantics/oracle-v1.json"
FIXTURES = ORACLE.parent / "fixtures"
SCHEMA = ROOT / "tools/baselines/fixed-int-semantics/schema-v1.json"
RUNNER = ROOT / "tools/baselines/fixed-int-semantics/run.py"

INTEGER_TYPES = {"u8", "i8", "u32", "i32", "u64", "i64"}
FAILURE_KINDS = {
    "arithmetic_overflow",
    "checked_overflow",
    "div_by_zero",
    "invalid_shift",
    "rem_by_zero",
    "signed_div_overflow",
}
VERDICTS = {"UNSUPPORTED", "UNKNOWN", "MISMATCH", "BOUNDED_ONLY", "PASS"}
SCOPES = {"concrete_input", "bounded", "unbounded", "none"}


def load_runner():
    spec = importlib.util.spec_from_file_location("fixed_int_semantics_runner", RUNNER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {RUNNER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate_report(document: dict) -> list[str]:
    errors: list[str] = []
    required = {
        "schema_version",
        "artifact_id",
        "commit",
        "targets_checked",
        "uncovered_items",
        "records",
    }
    if set(document) != required:
        errors.append(f"report keys must be {sorted(required)}")
    if document.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    if document.get("artifact_id") != "fixed-int-semantics":
        errors.append("artifact_id mismatch")
    if not isinstance(document.get("commit"), str) or not document["commit"]:
        errors.append("commit must be a non-empty string")

    targets = document.get("targets_checked")
    if not isinstance(targets, list) or {row.get("target_id") for row in targets} != {
        "native",
        "verify",
    }:
        errors.append("targets_checked must contain native and verify")
    else:
        for target in targets:
            if target.get("status") not in {"complete", "partial", "unavailable"}:
                errors.append(f"bad target status: {target.get('status')!r}")
            caps = target.get("capabilities")
            if not isinstance(caps, dict) or not {
                "applicable",
                "reason_code",
                "detail",
            }.issubset(caps):
                errors.append(f"bad capabilities for {target.get('target_id')}")
            if "kova_available" not in caps or "z3_available" not in caps:
                errors.append(f"missing availability flags for {target.get('target_id')}")

    uncovered = document.get("uncovered_items")
    if not isinstance(uncovered, list):
        errors.append("uncovered_items must be a list")
    else:
        keys = [
            (row.get("target_id"), row.get("item_id"), row.get("reason_code"))
            for row in uncovered
        ]
        if keys != sorted(keys):
            errors.append("uncovered_items must be sorted")

    records = document.get("records")
    if not isinstance(records, list):
        errors.append("records must be a list")
        return errors
    required_record = {
        "id",
        "case_id",
        "runner",
        "expected_outcome",
        "observed_outcome",
        "verdict",
        "reason_code",
        "evidence_scope",
    }
    record_keys = [(row.get("case_id"), row.get("runner")) for row in records]
    if record_keys != sorted(record_keys):
        errors.append("records must be sorted by case_id then runner")
    if len(record_keys) != len(set(record_keys)):
        errors.append("records must be unique per (case_id, runner)")
    for row in records:
        missing = required_record - set(row)
        if missing:
            errors.append(f"{row.get('id')}: missing {sorted(missing)}")
            continue
        if row["runner"] not in {"native", "verify"}:
            errors.append(f"{row['id']}: bad runner")
        if row["verdict"] not in VERDICTS:
            errors.append(f"{row['id']}: bad verdict")
        if row["evidence_scope"] not in SCOPES:
            errors.append(f"{row['id']}: bad evidence_scope")
        if not row["reason_code"]:
            errors.append(f"{row['id']}: empty reason_code")
        if row["verdict"] == "BOUNDED_ONLY":
            if not isinstance(row.get("bounds"), dict):
                errors.append(f"{row['id']}: BOUNDED_ONLY needs bounds")
            if not row.get("checked_property"):
                errors.append(f"{row['id']}: BOUNDED_ONLY needs checked_property")
        if row["verdict"] == "PASS" and row["evidence_scope"] == "none":
            errors.append(f"{row['id']}: PASS cannot use evidence_scope none")
    return errors


class FixedIntSemanticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.oracle = load_json(ORACLE)
        cls.cases = cls.oracle["cases"]
        cls.runner = load_runner()

    def test_oracle_integrity_and_required_coverage(self) -> None:
        self.assertEqual(self.oracle["schema_version"], 1)
        self.assertEqual(self.oracle["oracle_id"], "fixed-int-semantics")
        self.assertEqual(len(self.cases), 39)
        ids = [case["case_id"] for case in self.cases]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual({case["integer_type"] for case in self.cases}, INTEGER_TYPES)

        by_id = {case["case_id"]: case for case in self.cases}
        for mode in ("checked", "wrapping", "saturating", "trapping"):
            case = by_id[f"fixed_int_u8_255_plus_1_{mode}"]
            self.assertEqual(case["operands"], {"lhs": "255", "rhs": "1"})
        self.assertEqual(
            by_id["fixed_int_u8_255_plus_1_checked"]["expected_outcome"],
            {"kind": "failure", "value": "checked_overflow", "ty": None},
        )
        self.assertEqual(by_id["fixed_int_u8_255_plus_1_wrapping"]["expected_outcome"]["value"], "0")
        self.assertEqual(by_id["fixed_int_u8_255_plus_1_saturating"]["expected_outcome"]["value"], "255")
        self.assertEqual(
            by_id["fixed_int_u8_255_plus_1_trapping"]["expected_outcome"]["value"],
            "arithmetic_overflow",
        )
        self.assertEqual(
            by_id["fixed_int_i8_min_div_minus_one"]["expected_outcome"]["value"],
            "signed_div_overflow",
        )
        self.assertEqual(by_id["fixed_int_i8_min_rem_minus_one"]["expected_outcome"]["value"], "0")
        self.assertEqual(by_id["fixed_int_div_by_zero"]["expected_outcome"]["value"], "div_by_zero")
        self.assertEqual(by_id["fixed_int_rem_by_zero"]["expected_outcome"]["value"], "rem_by_zero")
        self.assertEqual(by_id["fixed_int_shift_negative"]["expected_outcome"]["value"], "invalid_shift")
        self.assertEqual(by_id["fixed_int_shift_ge_width"]["expected_outcome"]["value"], "invalid_shift")
        self.assertEqual(by_id["fixed_int_shift_drops_high_bits"]["expected_outcome"]["value"], "254")
        self.assertEqual(by_id["fixed_int_short_circuit_and"]["expected_outcome"]["value"], "false")
        self.assertEqual(by_id["fixed_int_short_circuit_or"]["expected_outcome"]["value"], "true")

        for case in self.cases:
            for operand in case["operands"].values():
                if operand is None:
                    continue
                self.assertIsInstance(operand, str, case["case_id"])
                if case["operator"] not in {"short_circuit_and", "short_circuit_or"}:
                    self.assertRegex(operand, r"^-?[0-9]+$", case["case_id"])
            expected = case["expected_outcome"]
            if expected["kind"] == "value":
                if expected["ty"] != "bool":
                    self.assertRegex(expected["value"], r"^-?[0-9]+$", case["case_id"])
            else:
                self.assertIn(expected["value"], FAILURE_KINDS, case["case_id"])

    def test_fixture_integrity(self) -> None:
        fixtures = []
        for case in self.cases:
            path = FIXTURES / case["fixture"]
            self.assertTrue(path.is_file(), f"missing fixture {path}")
            text = path.read_text(encoding="utf-8")
            self.assertIn(f"pub fn {case['witness']}()", text, case["case_id"])
            self.assertIn("fn main() -> i64", text, case["case_id"])
            fixtures.append(case["fixture"])
        self.assertEqual(len(fixtures), len(set(fixtures)))

    def test_report_schema_and_taxonomy_helpers(self) -> None:
        schema = load_json(SCHEMA)
        self.assertEqual(schema["$id"], "https://kova.dev/schemas/fixed-int-semantics.v1.json")
        self.assertEqual(
            set(schema["$defs"]["record"]["properties"]["verdict"]["enum"]), VERDICTS
        )

        case = next(
            case
            for case in self.runner.load_cases(ORACLE)
            if case.case_id == "fixed_int_u8_255_plus_1_wrapping"
        )
        observations = [
            self.runner.Observation(
                self.runner.Outcome("value", "0", "u8"),
                "ok",
                {},
                evidence_scope="concrete_input",
            ),
            self.runner.Observation(
                self.runner.Outcome("unknown", "runner_crash", None),
                "crash",
                {},
                evidence_scope="none",
            ),
            self.runner.Observation(
                self.runner.Outcome("value", "0", "u8"),
                "bounded",
                {},
                evidence_scope="bounded",
                bounds={"unroll": 8, "timeout_ms": 1000, "property_scope": "bounded"},
                checked_property="agreement within stated bounds",
            ),
            self.runner.Observation(
                self.runner.Outcome("unsupported", "missing_z3", None),
                "missing",
                {},
                evidence_scope="none",
            ),
        ]
        verdicts = [self.runner.record_for(case, "native", obs)["verdict"] for obs in observations]
        self.assertEqual(verdicts, ["PASS", "UNKNOWN", "BOUNDED_ONLY", "UNSUPPORTED"])

    def test_report_envelope_when_native_wrapper_is_available(self) -> None:
        kova = os.environ.get("KOVA_BIN")
        if not kova or not Path(kova).is_file():
            self.skipTest("set KOVA_BIN to run the native/verify comparison")
        with tempfile.TemporaryDirectory() as tmp:
            report_path = Path(tmp) / "fixed-int-semantics.v1.json"
            code = self.runner.main(
                ["--repo-root", str(ROOT), "--output-dir", tmp, "--kova-bin", kova]
            )
            self.assertTrue(report_path.is_file(), "runner must write evidence before exiting")
            report = load_json(report_path)
            self.assertEqual(validate_report(report), [])
            self.assertEqual(len(report["records"]), 2 * len(self.cases))
            self.assertEqual(
                {row["runner"] for row in report["records"]},
                {"native", "verify"},
            )
            mismatches = {
                row["case_id"]
                for row in report["records"]
                if row["verdict"] == "MISMATCH"
            }
            if code != 0:
                self.assertTrue(mismatches)


if __name__ == "__main__":
    unittest.main()
