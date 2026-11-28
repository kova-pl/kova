#!/usr/bin/env python3
"""Tests for RFC-0012 contract validation, proof cache, and verdicts."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.obs_hunt import proof_artifacts as artifacts
from scripts.obs_hunt import run_all_demos as demo


SOLVER = {
    "binary": "/opt/homebrew/bin/z3",
    "version": "Z3 version 5.4.1 - 64 bit",
    "options": ["-smt2", "-in"],
    "timeout_seconds": 10.0,
}
Z3_BINARY = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")
GOAL_ASSERTION_NAME = "rfc12_goal_negated"


def program_vc() -> dict:
    return {
        "version": 1,
        "id": "vc:slice:guarded",
        "scope": "program",
        "profile": "QF_LIA",
        "origin": {
            "build_id": "build:alpha",
            "input_digest": "sha256:input-alpha",
            "operation_ids": ["op:index"],
            "source": {
                "file": "src/slice.keel",
                "span": {"start": 10, "end": 18},
            },
        },
        "symbols": {
            "i": "Int",
            "len": "Int",
        },
        "premises": [
            {
                "id": "p:path",
                "basis": "path",
                "ref": "op:index",
                "expr": ["lt", ["v", "i"], ["v", "len"]],
            },
            {
                "id": "p:nonneg",
                "basis": "semantics",
                "ref": "op:index",
                "expr": ["le", ["int", "0"], ["v", "i"]],
            },
        ],
        "goal": ["in_bounds", ["v", "i"], ["v", "len"]],
        "bound": None,
    }


def trace_vc() -> dict:
    return {
        "version": 1,
        "id": "vc:trace:lock-order",
        "scope": "trace",
        "profile": "keel-qf-lia-trace-v1",
        "origin": {
            "build_id": "capture:abc",
            "input_digest": "sha256:capture-abc",
            "event_ids": ["e1", "e2"],
            "complete": True,
            "source": {"producer": "keel-obsd", "event": "e2"},
        },
        "symbols": {
            "blocked": "Bool",
            "depth": "Int",
        },
        "premises": [
            {
                "id": "p:observed",
                "basis": "observation",
                "ref": "event:e2",
                "expr": ["le", ["v", "depth"], ["int", "4"]],
            }
        ],
        "goal": ["v", "blocked"],
        "bound": {
            "kind": "interleavings",
            "max_steps": 64,
            "max_schedules": 16,
        },
    }


def compiler_slice_vcs() -> tuple[dict, dict]:
    semantics = [
        {
            "id": "p0",
            "basis": "semantics",
            "ref": "kir:SLICE_LEN:data",
            "expr": ["le", ["int", "0"], ["v", "data_len"]],
        },
        {
            "id": "p1",
            "basis": "semantics",
            "ref": "kir:param:lo:i64",
            "expr": ["le", ["int", "0"], ["v", "lo"]],
        },
        {
            "id": "p2",
            "basis": "semantics",
            "ref": "kir:param:hi:i64",
            "expr": ["le", ["int", "0"], ["v", "hi"]],
        },
    ]
    guarded_path = {
        "id": "p3",
        "basis": "path",
        "ref": "rfc12.contracts.slice_guarded:guard",
        "expr": [
            "and",
            ["le", ["v", "lo"], ["v", "hi"]],
            ["le", ["v", "hi"], ["v", "data_len"]],
        ],
    }
    weak_path = {
        "id": "p3",
        "basis": "path",
        "ref": "rfc12.contracts.slice_weak:guard",
        "expr": ["le", ["v", "lo"], ["v", "hi"]],
    }

    def vc(function: str, premises: list[dict]) -> dict:
        return {
            "version": 1,
            "id": f"rfc12.contracts.{function}:1.1.3.1.1.1:slice.bounds:deadbeef",
            "scope": "program",
            "profile": "QF_LIA",
            "origin": {
                "build_id": "compiler-build",
                "input_digest": "sha256:compiler-input",
                "operation_ids": [f"rfc12.contracts.{function}:1.1.3.1.1.1"],
                "source": {
                    "file": "rfc12_contracts.keel",
                    "line": 19,
                    "end_line": 19,
                },
            },
            "symbols": {
                "data_len": "Int",
                "hi": "Int",
                "lo": "Int",
            },
            "premises": copy.deepcopy(premises),
            "goal": [
                "in_slice",
                ["v", "lo"],
                ["v", "hi"],
                ["v", "data_len"],
            ],
            "bound": None,
        }

    return (
        vc("slice_guarded", [*semantics, guarded_path]),
        vc("slice_weak", [*semantics, weak_path]),
    )


def compiler_lowered_vcs(count: int = 64) -> tuple[dict, ...]:
    guarded, weakened = compiler_slice_vcs()
    vcs = [guarded, weakened]
    for index in range(max(0, count - len(vcs))):
        vc = copy.deepcopy(guarded)
        operation = f"rfc12.contracts.lowered_{index}:1.1"
        vc["id"] = f"{operation}:ownership.exit_cleanup:{index:016x}"
        vc["origin"]["operation_ids"] = [operation]
        vcs.append(vc)
    return tuple(vcs)


def compiler_status(vc: dict) -> str:
    if ".slice_guarded:" in vc["id"]:
        return "proved"
    if ".slice_weak:" in vc["id"]:
        return "countermodel"
    return "proved"


def result_for(
    vc: dict,
    status: str | None = None,
    *,
    evidence: dict | None = None,
) -> dict:
    if status is None:
        status = "proved" if vc["scope"] == "program" else "no_witness_within_bound"
    if evidence is None:
        evidence = default_evidence(vc, status)
    return {
        "version": 1,
        "vc_id": vc["id"],
        "scope": vc["scope"],
        "status": status,
        "reason": "solver-checked",
        "evidence": copy.deepcopy(evidence),
    }


def core_evidence(
    vc: dict,
    *,
    premise_ids: list[str] | None = None,
    include_goal: bool = True,
    minimal: bool = False,
    deletion_checks: list[dict] | None = None,
) -> dict:
    premise_ids = (
        [premise["id"] for premise in vc["premises"]]
        if premise_ids is None
        else premise_ids
    )
    assertions = [
        f"rfc12_premise_{index}"
        for index, premise in enumerate(vc["premises"])
        if premise["id"] in premise_ids
    ]
    if include_goal:
        assertions.append(GOAL_ASSERTION_NAME)
    return {
        "assertions": assertions,
        "premise_ids": list(premise_ids),
        "includes_negated_goal": include_goal,
        "minimal": minimal,
        "deletion_checks": list(deletion_checks or []),
    }


def default_evidence(vc: dict, status: str) -> dict:
    evidence = {
        "backend": "z3-cli",
        "solver": copy.deepcopy(SOLVER),
    }
    if status == "infeasible":
        evidence["feasibility"] = {"status": "unsat"}
        evidence["unsat_core"] = core_evidence(vc, include_goal=False)
        return evidence
    if status in {"proved", "no_witness_within_bound"}:
        evidence["feasibility"] = {"status": "sat"}
        evidence["refutation"] = {"status": "unsat"}
        evidence["unsat_core"] = core_evidence(vc)
        return evidence
    if status in {"countermodel", "witness"}:
        evidence["feasibility"] = {"status": "sat"}
        evidence["refutation"] = {"status": "sat"}
        evidence["model"] = {
            name: index if sort == "Int" else False
            for index, (name, sort) in enumerate(vc["symbols"].items())
        }
    return evidence


def identity_kwargs(**overrides):
    values = {
        "dependencies": ["contract:slice:v1"],
        "prelude_digest": "sha256:prelude-v1",
        "emitter_digest": "sha256:emitter-v1",
        "solver": copy.deepcopy(SOLVER),
        "why3_driver": {"name": "z3", "version": "4.8.12"},
    }
    values.update(overrides)
    return values


class ContractSchemaTests(unittest.TestCase):
    def test_schema_is_draft_2020_12_and_has_required_definitions(self):
        schema = artifacts.load_contract_schema()
        self.assertEqual(
            schema["$schema"],
            "https://json-schema.org/draft/2020-12/schema",
        )
        self.assertTrue(
            {
                "TraceV1",
                "VCV1",
                "Expression",
                "ResultV1",
                "UnsatCoreEvidenceV1",
                "UnsatCoreDeletionCheckV1",
                "ProofArtifactV1",
            }
            <= set(schema["$defs"])
        )
        vc_conditions = schema["$defs"]["VCV1"]["allOf"]
        program_then = next(
            condition["then"]
            for condition in vc_conditions
            if condition["if"]["properties"]["scope"]["const"] == "program"
        )
        self.assertNotIn(
            "observation",
            program_then["properties"]["premises"]["items"]["properties"]["basis"][
                "enum"
            ],
        )
        result_conditions = schema["$defs"]["ResultV1"]["allOf"]
        self.assertTrue(
            any(
                "no_witness_within_bound"
                in condition["if"]["properties"]["status"].get("enum", [])
                and condition["then"]["properties"]["scope"]["const"] == "trace"
                for condition in result_conditions
            )
        )
        operators = set(schema["$defs"]["BinaryExpr"]["prefixItems"][0]["enum"])
        operators.add(schema["$defs"]["VarExpr"]["prefixItems"][0]["const"])
        operators.add(schema["$defs"]["IntExpr"]["prefixItems"][0]["const"])
        operators.add(schema["$defs"]["BoolExpr"]["prefixItems"][0]["const"])
        operators.add(schema["$defs"]["NotExpr"]["prefixItems"][0]["const"])
        operators.add(schema["$defs"]["IteExpr"]["prefixItems"][0]["const"])
        operators.add(
            schema["$defs"]["MulConstExpr"]["oneOf"][0]["prefixItems"][0]["const"]
        )
        operators.add(schema["$defs"]["InBoundsExpr"]["prefixItems"][0]["const"])
        operators.add(schema["$defs"]["InSliceExpr"]["prefixItems"][0]["const"])
        self.assertEqual(
            operators,
            {
                "v",
                "int",
                "bool",
                "and",
                "or",
                "implies",
                "eq",
                "lt",
                "le",
                "add",
                "sub",
                "not",
                "ite",
                "mul_const",
                "in_bounds",
                "in_slice",
            },
        )

    def test_valid_trace_vc_result_and_artifact(self):
        trace = {
            "version": 1,
            "producer": "keel-obsd",
            "producer_version": "1.2.3",
            "build_id": "build:alpha",
            "complete": True,
            "events": [
                {
                    "id": "e1",
                    "task": "task-1",
                    "seq": 0,
                    "kind": "lock_acquire",
                    "object": "lock:42@generation:1",
                    "peer": None,
                    "source": {"file": "src/a.keel", "line": 7},
                },
                {
                    "id": "e2",
                    "task": "task-2",
                    "seq": 0,
                    "kind": "lock_acquire",
                    "object": "lock:7@generation:1",
                    "peer": "e1",
                    "source": None,
                },
            ],
        }
        artifacts.validate_trace_v1(trace)
        artifacts.validate_vc_v1(program_vc())
        artifacts.validate_vc_v1(trace_vc())
        result = result_for(program_vc())
        artifacts.validate_result_v1(result)
        artifact = artifacts.build_proof_artifact(
            program_vc(),
            result,
            **identity_kwargs(),
        )
        artifacts.validate_proof_artifact(artifact)
        artifacts.validate_record(artifact)
        self.assertTrue(artifacts.is_valid_record(trace, kind="trace"))

    def test_trace_rejects_duplicate_ids_bad_sequences_and_structured_ids(self):
        trace = {
            "version": 1,
            "producer": "keel-obsd",
            "producer_version": "1",
            "build_id": "b",
            "complete": True,
            "events": [
                {
                    "id": "e1",
                    "task": "t",
                    "seq": 0,
                    "kind": "read",
                    "object": None,
                    "peer": None,
                    "source": None,
                }
            ],
        }
        duplicate = copy.deepcopy(trace)
        duplicate["events"].append(copy.deepcopy(duplicate["events"][0]))
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_trace_v1(duplicate)

        negative_seq = copy.deepcopy(trace)
        negative_seq["events"][0]["seq"] = -1
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_trace_v1(negative_seq)

        structured_id = copy.deepcopy(trace)
        structured_id["events"][0]["object"] = {"slot": 1}
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_trace_v1(structured_id)

    def test_vc_type_checking_rejects_ill_typed_expressions(self):
        invalid_vcs = []

        unresolved = program_vc()
        unresolved["goal"] = ["v", "missing"]
        invalid_vcs.append(unresolved)

        wrong_and = program_vc()
        wrong_and["goal"] = ["and", ["v", "i"], ["v", "len"]]
        invalid_vcs.append(wrong_and)

        wrong_eq = program_vc()
        wrong_eq["goal"] = ["eq", ["v", "i"], ["bool", True]]
        invalid_vcs.append(wrong_eq)

        wrong_ite = program_vc()
        wrong_ite["goal"] = [
            "ite",
            ["v", "i"],
            ["bool", True],
            ["bool", False],
        ]
        invalid_vcs.append(wrong_ite)

        unknown_operator = program_vc()
        unknown_operator["goal"] = ["xor", ["bool", True], ["bool", False]]
        invalid_vcs.append(unknown_operator)

        for vc in invalid_vcs:
            with self.subTest(vc=vc["goal"]):
                with self.assertRaises(artifacts.ContractValidationError):
                    artifacts.validate_vc_v1(vc)

    def test_vc_rejects_duplicate_premises_and_scope_misuse(self):
        duplicate = program_vc()
        duplicate["premises"].append(copy.deepcopy(duplicate["premises"][0]))
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_vc_v1(duplicate)

        observation = program_vc()
        observation["premises"][0]["basis"] = "observation"
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_vc_v1(observation)

        trace_without_bound = trace_vc()
        trace_without_bound["bound"] = None
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_vc_v1(trace_without_bound)

        trace_without_complete = trace_vc()
        trace_without_complete["origin"].pop("complete")
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_vc_v1(trace_without_complete)

        program_with_bound = program_vc()
        program_with_bound["bound"] = {"max_steps": 1}
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_vc_v1(program_with_bound)

    def test_result_enforces_scope_status_matrix_and_unknown_status(self):
        for vc, status in [
            (trace_vc(), "proved"),
            (trace_vc(), "countermodel"),
            (program_vc(), "witness"),
            (program_vc(), "no_witness_within_bound"),
        ]:
            with self.subTest(scope=vc["scope"], status=status):
                with self.assertRaises(artifacts.ContractValidationError):
                    artifacts.validate_result_v1(result_for(vc, status))

        for vc, status in [
            (program_vc(), "proved"),
            (program_vc(), "countermodel"),
            (trace_vc(), "witness"),
            (trace_vc(), "no_witness_within_bound"),
            (program_vc(), "infeasible"),
            (trace_vc(), "infeasible"),
        ]:
            with self.subTest(scope=vc["scope"], valid_status=status):
                artifacts.validate_result_v1(result_for(vc, status))

        unknown = result_for(program_vc())
        unknown["status"] = "maybe"
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_result_v1(unknown)

    def test_unsat_core_evidence_matches_backend_object_format(self):
        vc = program_vc()
        result = result_for(vc)
        artifacts.validate_result_v1(result)

        legacy = result_for(vc)
        legacy["evidence"]["unsat_core"] = ["p:path", GOAL_ASSERTION_NAME]
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_result_v1(legacy)

        malformed = result_for(vc)
        malformed["evidence"]["unsat_core"]["deletion_checks"] = [
            {"removed": "p:path", "status": "unsat"}
        ]
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_result_v1(malformed)

        mismatch = result_for(vc)
        mismatch["evidence"]["unsat_core"]["premise_ids"] = ["p:nonneg"]
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_result_evidence(mismatch, vc)

    def test_expression_helpers_cover_literals_and_bounds(self):
        symbols = {"i": "Int", "len": "Int", "flag": "Bool"}
        cases = [
            (["bool", True], "Bool"),
            (["int", "-7"], "Int"),
            (["add", ["v", "i"], ["int", "1"]], "Int"),
            (["mul_const", ["v", "i"], "2"], "Int"),
            (["mul_const", "2", ["v", "i"]], "Int"),
            (["mul_const", ["v", "i"], 2], "Int"),
            (["mul_const", ["int", "2"], ["v", "i"]], "Int"),
            (["in_bounds", ["v", "i"], ["v", "len"]], "Bool"),
            (
                [
                    "in_slice",
                    ["int", "0"],
                    ["v", "i"],
                    ["v", "len"],
                ],
                "Bool",
            ),
        ]
        for expression, expected in cases:
            with self.subTest(expression=expression):
                self.assertEqual(
                    artifacts.typecheck_expression(expression, symbols),
                    expected,
                )

    def test_strict_json_loader_rejects_duplicate_object_keys(self):
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.loads_json_strict(
                '{"symbols":{"i":"Int","i":"Bool"},"goal":["bool",true]}'
            )


class CacheIdentityTests(unittest.TestCase):
    def test_source_locations_and_premise_refs_do_not_change_identity(self):
        vc = program_vc()
        original = artifacts.compute_cache_key(vc, **identity_kwargs())

        moved = copy.deepcopy(vc)
        moved["id"] = "vc:slice:guarded:moved"
        moved["origin"]["build_id"] = "build:moved"
        moved["origin"]["source"] = {
            "file": "src/moved.keel",
            "span": {"start": 300, "end": 308},
        }
        moved["premises"][0]["ref"] = "op:index:moved"
        self.assertEqual(
            original,
            artifacts.compute_cache_key(moved, **identity_kwargs()),
        )

    def test_semantic_profile_and_dependency_changes_invalidate(self):
        vc = program_vc()
        original = artifacts.compute_cache_key(vc, **identity_kwargs())

        semantic = copy.deepcopy(vc)
        semantic["goal"] = ["le", ["v", "i"], ["v", "len"]]
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(semantic, **identity_kwargs()),
        )

        profile = copy.deepcopy(vc)
        profile["profile"] = "QF_LIA_WRAPPING"
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(profile, **identity_kwargs()),
        )

        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(
                vc,
                **identity_kwargs(dependencies=["contract:slice:v2"]),
            ),
        )

    def test_prelude_emitter_solver_and_driver_identity_invalidate(self):
        vc = program_vc()
        original = artifacts.compute_cache_key(vc, **identity_kwargs())

        for field, value in [
            ("prelude_digest", "sha256:prelude-v2"),
            ("emitter_digest", "sha256:emitter-v2"),
        ]:
            with self.subTest(field=field):
                self.assertNotEqual(
                    original,
                    artifacts.compute_cache_key(
                        vc,
                        **identity_kwargs(**{field: value}),
                    ),
                )

        for solver in [
            {**SOLVER, "binary": "/usr/local/bin/z3"},
            {**SOLVER, "version": "Z3 version 4.13.0"},
            {**SOLVER, "options": ["-smt2", "-in", "-t:5000"]},
            {**SOLVER, "timeout_seconds": 30.0},
        ]:
            with self.subTest(solver=solver):
                self.assertNotEqual(
                    original,
                    artifacts.compute_cache_key(
                        vc,
                        **identity_kwargs(solver=solver),
                    ),
                )

        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(
                vc,
                **identity_kwargs(why3_driver={"name": "z3", "version": "5.0"}),
            ),
        )

    def test_trace_identity_binds_build_and_completeness(self):
        vc = trace_vc()
        original = artifacts.compute_cache_key(vc, **identity_kwargs())

        changed_build = copy.deepcopy(vc)
        changed_build["origin"]["build_id"] = "capture:other"
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(changed_build, **identity_kwargs()),
        )

        changed_input = copy.deepcopy(vc)
        changed_input["origin"]["input_digest"] = "sha256:capture-other"
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(changed_input, **identity_kwargs()),
        )

        incomplete = copy.deepcopy(vc)
        incomplete["origin"]["complete"] = False
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(incomplete, **identity_kwargs()),
        )

        changed_bound = copy.deepcopy(vc)
        changed_bound["bound"]["max_steps"] = 65
        self.assertNotEqual(
            original,
            artifacts.compute_cache_key(changed_bound, **identity_kwargs()),
        )

    def test_program_origin_build_does_not_invalidate(self):
        vc = program_vc()
        other = copy.deepcopy(vc)
        other["origin"]["build_id"] = "build:beta"
        self.assertEqual(
            artifacts.compute_cache_key(vc, **identity_kwargs()),
            artifacts.compute_cache_key(other, **identity_kwargs()),
        )

        other["origin"]["input_digest"] = "sha256:input-beta"
        self.assertNotEqual(
            artifacts.compute_cache_key(vc, **identity_kwargs()),
            artifacts.compute_cache_key(other, **identity_kwargs()),
        )


class ProofCacheTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.cache = artifacts.ProofCache(
            self.tempdir.name,
            **identity_kwargs(),
        )

    def test_cache_hit_remaps_current_source_and_vc_id(self):
        vc = program_vc()
        result = result_for(vc)
        published = self.cache.put(vc, result)
        self.assertIsNotNone(published)

        target = self.cache.path_for(vc)
        self.assertTrue(target.is_file())
        self.assertEqual(target.name, f"{published['cache_key']}.json")

        moved = copy.deepcopy(vc)
        moved["id"] = "vc:slice:guarded:moved"
        moved["origin"]["source"] = {
            "file": "src/moved.keel",
            "span": {"start": 500, "end": 508},
        }
        moved["premises"][0]["ref"] = "op:index:moved"
        hit = self.cache.get(moved)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["result"]["vc_id"], moved["id"])
        self.assertEqual(hit["vc"]["id"], moved["id"])
        self.assertEqual(hit["source_map"][0]["source"]["file"], "src/moved.keel")
        self.assertEqual(
            hit["source_map"][1]["ref"],
            "op:index:moved",
        )

    def test_semantic_profile_prelude_and_solver_changes_miss(self):
        vc = program_vc()
        self.assertIsNotNone(self.cache.put(vc, result_for(vc)))

        semantic = copy.deepcopy(vc)
        semantic["goal"] = ["le", ["v", "i"], ["v", "len"]]
        self.assertIsNone(self.cache.get(semantic))

        profile = copy.deepcopy(vc)
        profile["profile"] = "QF_LIA_WRAPPING"
        self.assertIsNone(self.cache.get(profile))

        other_prelude = artifacts.ProofCache(
            self.tempdir.name,
            **identity_kwargs(prelude_digest="sha256:prelude-v2"),
        )
        self.assertIsNone(other_prelude.get(vc))

        other_solver = artifacts.ProofCache(
            self.tempdir.name,
            **identity_kwargs(solver={**SOLVER, "version": "Z3 version 5.5.0"}),
        )
        self.assertIsNone(other_solver.get(vc))

        other_timeout = artifacts.ProofCache(
            self.tempdir.name,
            **identity_kwargs(solver={**SOLVER, "timeout_seconds": 20.0}),
        )
        self.assertIsNone(other_timeout.get(vc))

    def test_never_caches_unknown_unsupported_error_timeout_or_smt_error(self):
        vc = program_vc()
        cases = [
            result_for(vc, "unknown"),
            result_for(vc, "unsupported"),
            result_for(vc, "error", evidence={"error": "tool failed"}),
            result_for(
                vc,
                "unknown",
                evidence={"timeout": True, "reason": "solver timeout"},
            ),
            result_for(vc, "proved", evidence={"smt_error": True}),
            result_for(
                vc,
                "proved",
                evidence={"solver_transcript": "(error \"bad assertion\")"},
            ),
        ]
        for result in cases:
            with self.subTest(status=result["status"], evidence=result["evidence"]):
                self.assertFalse(artifacts.is_cacheable_result(result))
                self.assertIsNone(self.cache.put(vc, result))
                self.assertFalse(self.cache.path_for(vc).exists())
                self.assertIsNone(self.cache.get(vc))

    def test_interrupted_replace_preserves_existing_valid_entry(self):
        vc = program_vc()
        result = result_for(vc)
        self.assertIsNotNone(self.cache.put(vc, result))
        target = self.cache.path_for(vc)
        original_bytes = target.read_bytes()

        with mock.patch.object(
            artifacts.os,
            "replace",
            side_effect=OSError("simulated interruption"),
        ):
            with self.assertRaises(OSError):
                self.cache.put(vc, result)

        self.assertEqual(target.read_bytes(), original_bytes)
        self.assertIsNotNone(self.cache.get(vc))
        leftovers = list(target.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_stray_partial_temp_files_do_not_affect_lookup(self):
        vc = program_vc()
        self.assertIsNotNone(self.cache.put(vc, result_for(vc)))
        target = self.cache.path_for(vc)
        partial = target.parent / f".{target.name}.interrupted.tmp"
        partial.write_text('{"version": 1, "truncated":', encoding="utf-8")

        hit = self.cache.get(vc)
        self.assertIsNotNone(hit)
        self.assertTrue(partial.exists())

    def test_corrupt_published_artifact_is_a_miss(self):
        vc = program_vc()
        self.assertIsNotNone(self.cache.put(vc, result_for(vc)))
        self.cache.path_for(vc).write_text('{"cache_key":', encoding="utf-8")
        self.assertIsNone(self.cache.get(vc))

    def test_invalid_utf8_published_artifact_is_a_miss(self):
        vc = program_vc()
        self.assertIsNotNone(self.cache.put(vc, result_for(vc)))
        target = self.cache.path_for(vc)
        target.write_bytes(b'{"version":1,"note":"\xe2\x82')
        self.assertIsNone(self.cache.get(vc))

    def test_lookup_rejects_artifact_filed_under_a_different_key(self):
        vc = program_vc()
        source_cache = artifacts.ProofCache(
            self.tempdir.name,
            **identity_kwargs(),
        )
        published = source_cache.put(vc, result_for(vc))
        self.assertIsNotNone(published)

        variants = [
            ("solver-version", {"solver": {**SOLVER, "version": "Z3 version 5.5.0"}}),
            ("solver-options", {"solver": {**SOLVER, "options": ["-smt2", "-in", "-t:1"]}}),
            ("prelude-digest", {"prelude_digest": "sha256:prelude-v2"}),
        ]
        for label, overrides in variants:
            with self.subTest(variant=label):
                target_cache = artifacts.ProofCache(
                    self.tempdir.name,
                    **identity_kwargs(**overrides),
                )
                target = target_cache.path_for(vc)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(
                    artifacts.canonical_json(published) + "\n",
                    encoding="utf-8",
                )
                self.assertNotEqual(
                    published["cache_key"],
                    target_cache.key_for(vc),
                )
                self.assertIsNone(target_cache.get(vc))

    def test_verdict_and_evidence_are_bound_to_payload_digest(self):
        vc = program_vc()
        result = result_for(vc, "countermodel")
        published = self.cache.put(vc, result)
        self.assertIsNotNone(published)

        tampered = copy.deepcopy(published)
        tampered["result"]["status"] = "proved"
        self.cache.path_for(vc).write_text(
            artifacts.canonical_json(tampered) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(self.cache.get(vc))
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_proof_artifact(tampered)

    def test_proved_requires_consistent_nonempty_evidence(self):
        vc = program_vc()
        empty = result_for(vc, "proved", evidence={})
        self.assertFalse(artifacts.is_cacheable_result(empty, vc=vc))
        self.assertIsNone(self.cache.put(vc, empty))

        contradictory = result_for(vc, "proved")
        contradictory["evidence"]["refutation"]["status"] = "sat"
        self.assertFalse(artifacts.is_cacheable_result(contradictory, vc=vc))
        self.assertIsNone(self.cache.put(vc, contradictory))

        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                contradictory,
                **identity_kwargs(),
            )

    def test_tampered_cache_key_is_rejected(self):
        vc = program_vc()
        artifact = artifacts.build_proof_artifact(
            vc,
            result_for(vc),
            **identity_kwargs(),
        )
        artifact["cache_key"] = "0" * 64
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.validate_proof_artifact(artifact)

    def test_trace_completeness_change_misses(self):
        vc = trace_vc()
        result = result_for(vc, "no_witness_within_bound")
        self.assertIsNotNone(self.cache.put(vc, result))

        incomplete = copy.deepcopy(vc)
        incomplete["origin"]["complete"] = False
        self.assertIsNone(self.cache.get(incomplete))

        moved = copy.deepcopy(vc)
        moved["origin"]["source"] = {"producer": "flight-recorder", "event": "e2"}
        self.assertIsNotNone(self.cache.get(moved))

    def test_incomplete_trace_negative_results_are_never_published(self):
        vc = trace_vc()
        vc["origin"]["complete"] = False
        result = result_for(vc, "no_witness_within_bound")
        self.assertFalse(artifacts.is_cacheable_result(result, vc=vc))
        self.assertIsNone(self.cache.put(vc, result))
        self.assertFalse(self.cache.path_for(vc).exists())

        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(),
            )

    def test_lookup_rejects_resigned_incomplete_trace_negative_result(self):
        complete = trace_vc()
        result = result_for(complete, "no_witness_within_bound")
        artifact = artifacts.build_proof_artifact(
            complete,
            result,
            **identity_kwargs(),
        )
        incomplete = copy.deepcopy(complete)
        incomplete["origin"]["complete"] = False
        artifact["vc"] = copy.deepcopy(incomplete)
        artifact["result"]["vc_id"] = incomplete["id"]
        artifact["cache_key"] = artifacts.compute_cache_key(
            incomplete,
            **identity_kwargs(),
        )
        artifact["payload_digest"] = artifacts.compute_payload_digest(
            artifact["vc"],
            artifact["result"],
            dependencies=artifact["dependencies"],
            prelude_digest=artifact["prelude_digest"],
            emitter_digest=artifact["emitter_digest"],
            solver=artifact["solver"],
            why3_driver=artifact["why3_driver"],
            minimization=artifact["minimization"],
        )
        target = self.cache.path_for(incomplete)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            artifacts.canonical_json(artifact) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(self.cache.get(incomplete))

    def test_origin_span_fallback_is_remapped(self):
        vc = program_vc()
        vc["origin"].pop("source")
        vc["origin"]["span"] = {
            "file": "src/slice.keel",
            "line": 20,
            "col": 1,
            "end_line": 22,
            "end_col": 2,
        }
        self.assertIsNotNone(self.cache.put(vc, result_for(vc)))

        moved = copy.deepcopy(vc)
        moved["origin"]["span"]["line"] = 80
        hit = self.cache.get(moved)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["source_map"][0]["source"]["line"], 80)


class ProvenanceTests(unittest.TestCase):
    def test_minimization_and_replay_provenance_round_trip(self):
        vc = program_vc()
        result = result_for(vc)
        provenance = artifacts.make_minimization_provenance(
            unsat_core_mode="deletion_check",
            assertion_ids=("p:path", "p:nonneg"),
            minimal=True,
            deletion_checks=2,
            deleted_assertion_ids=("p:nonneg",),
            replay_status="budget_exhausted",
            shrink_budget=8,
            replay_attempts=8,
            causal_event_ids=("e1", "e2"),
            shrunk_event_ids=("e2",),
        )
        artifact = artifacts.build_proof_artifact(
            vc,
            result,
            minimization=provenance,
            **identity_kwargs(),
        )
        self.assertEqual(artifact["minimization"], provenance)

    def test_sufficient_subset_cannot_claim_minimality(self):
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.make_minimization_provenance(
                unsat_core_mode="sufficient_subset",
                assertion_ids=("p:path",),
                minimal=True,
            )

    def test_minimal_core_requires_actual_deletion_checks(self):
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.make_minimization_provenance(
                unsat_core_mode="deletion_check",
                assertion_ids=("p:path",),
                minimal=True,
            )

    def test_artifact_derives_conservative_minimization_provenance(self):
        vc = program_vc()
        proved = result_for(vc, "proved")
        proved["evidence"]["unsat_core"] = core_evidence(
            vc,
            premise_ids=["p:path", "p:nonneg"],
        )
        proved_artifact = artifacts.build_proof_artifact(
            vc,
            proved,
            **identity_kwargs(),
        )
        self.assertEqual(
            proved_artifact["minimization"]["unsat_core"],
            {
                "mode": "sufficient_subset",
                "assertion_ids": ["p:path", "p:nonneg"],
                "minimal": False,
            },
        )

        countermodel = result_for(vc, "countermodel")
        countermodel_artifact = artifacts.build_proof_artifact(
            vc,
            countermodel,
            **identity_kwargs(),
        )
        self.assertEqual(
            countermodel_artifact["minimization"]["replay"]["status"],
            "not_attempted",
        )
        self.assertEqual(
            countermodel_artifact["minimization"]["replay"]["shrink_budget"],
            0,
        )

    def test_backend_deletion_checks_are_preserved_in_artifact(self):
        vc = program_vc()
        result = result_for(vc, "proved")
        result["evidence"]["unsat_core"] = core_evidence(
            vc,
            premise_ids=["p:path"],
            minimal=True,
            deletion_checks=[
                {
                    "removed": "rfc12_premise_1",
                    "remaining": [
                        "rfc12_premise_0",
                        GOAL_ASSERTION_NAME,
                    ],
                    "status": "unsat",
                },
                {
                    "removed": "rfc12_premise_0",
                    "remaining": [
                        "rfc12_premise_1",
                        GOAL_ASSERTION_NAME,
                    ],
                    "status": "sat",
                },
            ],
        )
        artifact = artifacts.build_proof_artifact(
            vc,
            result,
            **identity_kwargs(),
        )
        core = artifact["minimization"]["unsat_core"]
        self.assertEqual(core["mode"], "deletion_check")
        self.assertTrue(core["minimal"])
        self.assertEqual(core["deletion_checks"], 2)
        self.assertEqual(core["deleted_assertion_ids"], ["rfc12_premise_1"])
        self.assertIn("deletion checks", core["note"])

    def test_proved_premise_requires_validated_transitive_dependency(self):
        vc = program_vc()
        vc["premises"].append(
            {
                "id": "p:proved",
                "basis": "proved",
                "ref": "proof:slice-guard",
                "expr": ["le", ["int", "0"], ["v", "i"]],
            }
        )
        result = result_for(vc)
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(vc, result, **identity_kwargs())

        for dependencies in [
            ["proof:slice-guard"],
            [
                {
                    "id": "proof:slice-guard",
                    "digest": "sha256:proof",
                    "validated": True,
                    "scope": "program",
                    "status": "proved",
                }
            ],
        ]:
            with self.subTest(dependencies=dependencies):
                with self.assertRaises(artifacts.ContractValidationError):
                    artifacts.build_proof_artifact(
                        vc,
                        result,
                        **identity_kwargs(dependencies=dependencies),
                    )

        proof_vc = program_vc()
        proof_vc["id"] = "vc:proof:nonnegative"
        proof_vc["goal"] = ["le", ["int", "0"], ["v", "i"]]
        proof = artifacts.build_proof_artifact(
            proof_vc,
            result_for(proof_vc),
            dependencies=["contract:slice:v1"],
            prelude_digest="sha256:prelude-v1",
            emitter_digest="sha256:emitter-v1",
            solver=copy.deepcopy(SOLVER),
            why3_driver={"name": "z3", "version": "4.8.12"},
        )
        dependency = {
            "id": "proof:slice-guard",
            "digest": proof["cache_key"],
            "artifact": proof,
        }
        artifact = artifacts.build_proof_artifact(
            vc,
            result,
            **identity_kwargs(dependencies=[dependency]),
        )
        artifacts.validate_proof_artifact(artifact)

        bad_digest = copy.deepcopy(dependency)
        bad_digest["digest"] = "0" * 64
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(dependencies=[bad_digest]),
            )

        contradictory_status = copy.deepcopy(dependency)
        contradictory_status["status"] = "no_witness_within_bound"
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(dependencies=[contradictory_status]),
            )

        wrong_goal = copy.deepcopy(proof_vc)
        wrong_goal["id"] = "vc:proof:wrong-goal"
        wrong_goal["goal"] = ["le", ["int", "0"], ["v", "len"]]
        wrong_goal_artifact = artifacts.build_proof_artifact(
            wrong_goal,
            result_for(wrong_goal),
            dependencies=["contract:slice:v1"],
            prelude_digest="sha256:prelude-v1",
            emitter_digest="sha256:emitter-v1",
            solver=copy.deepcopy(SOLVER),
            why3_driver={"name": "z3", "version": "4.8.12"},
        )
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(
                    dependencies=[
                        {
                            "id": "proof:slice-guard",
                            "digest": wrong_goal_artifact["cache_key"],
                            "artifact": wrong_goal_artifact,
                        }
                    ]
                ),
            )

        inapplicable = copy.deepcopy(proof_vc)
        inapplicable["id"] = "vc:proof:inapplicable"
        inapplicable["premises"].append(
            {
                "id": "p:other-path",
                "basis": "path",
                "ref": "op:other",
                "expr": ["lt", ["v", "len"], ["int", "8"]],
            }
        )
        inapplicable_artifact = artifacts.build_proof_artifact(
            inapplicable,
            result_for(inapplicable),
            dependencies=["contract:slice:v1"],
            prelude_digest="sha256:prelude-v1",
            emitter_digest="sha256:emitter-v1",
            solver=copy.deepcopy(SOLVER),
            why3_driver={"name": "z3", "version": "4.8.12"},
        )
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(
                    dependencies=[
                        {
                            "id": "proof:slice-guard",
                            "digest": inapplicable_artifact["cache_key"],
                            "artifact": inapplicable_artifact,
                        }
                    ]
                ),
            )

        trace_proof = trace_vc()
        trace_proof["id"] = "vc:proof:trace"
        trace_proof["symbols"] = {"i": "Int", "len": "Int"}
        trace_proof["premises"] = []
        trace_proof["goal"] = ["le", ["int", "0"], ["v", "i"]]
        trace_artifact = artifacts.build_proof_artifact(
            trace_proof,
            result_for(trace_proof, "witness"),
            dependencies=["contract:slice:v1"],
            prelude_digest="sha256:prelude-v1",
            emitter_digest="sha256:emitter-v1",
            solver=copy.deepcopy(SOLVER),
            why3_driver={"name": "z3", "version": "4.8.12"},
        )
        with self.assertRaises(artifacts.ContractValidationError):
            artifacts.build_proof_artifact(
                vc,
                result,
                **identity_kwargs(
                    dependencies=[
                        {
                            "id": "proof:slice-guard",
                            "digest": trace_artifact["cache_key"],
                            "artifact": trace_artifact,
                        }
                    ]
                ),
            )


class BatchVerdictTests(unittest.TestCase):
    def test_exit_code_mapping(self):
        matrix = {
            "proved": 0,
            "no_witness_within_bound": 0,
            "countermodel": 1,
            "witness": 1,
            "infeasible": 2,
            "unsupported": 2,
            "unknown": 3,
            "error": 3,
        }
        for status, expected in matrix.items():
            with self.subTest(status=status):
                self.assertEqual(artifacts.VERDICT_EXIT_CODES[status], expected)

    def test_batch_precedence_is_one_then_two_then_three_then_zero(self):
        program = program_vc()
        trace = trace_vc()
        cases = [
            (["proved"], 0),
            (["proved", "infeasible"], 2),
            (["proved", "witness"], 1),
            (["witness", "infeasible"], 1),
            (["proved", "unknown"], 3),
            (["infeasible", "unknown"], 2),
            (["witness", "error"], 1),
        ]
        for statuses, expected in cases:
            results = []
            for index, status in enumerate(statuses):
                vc = copy.deepcopy(trace if status in {"witness"} else program)
                vc["id"] = f"vc:{index}"
                result = result_for(vc, status)
                results.append(result)
            with self.subTest(statuses=statuses):
                batch = artifacts.aggregate_verdicts(results)
                self.assertEqual(batch.exit_code, expected)

    def test_counterexample_outranks_an_invalid_record(self):
        vc = program_vc()
        countermodel = result_for(vc, "countermodel")
        invalid = result_for(vc, "proved")
        invalid["vc_id"] = "vc:invalid"
        invalid["status"] = "not-a-status"
        batch = artifacts.aggregate_verdicts([countermodel, invalid])
        self.assertEqual(batch.exit_code, 1)
        self.assertFalse(batch.ok)
        self.assertEqual(batch.statuses, {vc["id"]: "countermodel"})
        self.assertTrue(any("invalid" in failure for failure in batch.failures))

    def test_empty_batch_fails_closed(self):
        batch = artifacts.aggregate_verdicts([])
        self.assertEqual(batch.exit_code, 2)
        self.assertFalse(batch.ok)
        self.assertIn("empty", batch.failures[0])

    def test_unknown_and_unsupported_are_non_conclusive(self):
        vc = program_vc()
        batch = artifacts.aggregate_verdicts([result_for(vc, "unknown")])
        self.assertEqual(batch.exit_code, 3)
        self.assertFalse(batch.ok)
        self.assertFalse(batch.expected_ok)

        unsupported = artifacts.aggregate_verdicts(
            [result_for(vc, "unsupported")]
        )
        self.assertEqual(unsupported.exit_code, 2)
        self.assertFalse(unsupported.ok)

        mismatch = artifacts.aggregate_verdicts(
            [result_for(vc, "unknown")],
            expected={vc["id"]: "proved"},
        )
        self.assertEqual(mismatch.exit_code, 2)
        self.assertFalse(mismatch.ok)

    def test_input_errors_are_invalid_schema_class(self):
        vc = program_vc()
        input_error = result_for(
            vc,
            "error",
            evidence={"kind": "validation", "errors": ["bad scope"]},
        )
        batch = artifacts.aggregate_verdicts([input_error])
        self.assertEqual(batch.exit_code, 2)
        self.assertFalse(batch.ok)

        solver_error = result_for(
            vc,
            "error",
            evidence={"kind": "solver", "error": "solver crashed"},
        )
        batch = artifacts.aggregate_verdicts([solver_error])
        self.assertEqual(batch.exit_code, 3)
        self.assertFalse(batch.ok)

    def test_expected_error_is_never_successful(self):
        vc = program_vc()
        batch = artifacts.aggregate_verdicts(
            [result_for(vc, "error")],
            expected={vc["id"]: "error"},
        )
        self.assertEqual(batch.exit_code, 3)
        self.assertFalse(batch.ok)
        self.assertTrue(batch.failures)

    def test_smt_error_escalates_even_with_proved_status(self):
        vc = program_vc()
        result = result_for(
            vc,
            "proved",
            evidence={"solver_transcript": "(error \"sort mismatch\")"},
        )
        batch = artifacts.aggregate_verdicts([result])
        self.assertEqual(batch.exit_code, 3)
        self.assertFalse(batch.ok)
        self.assertTrue(any("SMT" in failure for failure in batch.failures))

    def test_expected_negative_verdict_is_a_successful_assertion(self):
        vc = program_vc()
        batch = artifacts.assert_expected_verdicts(
            [result_for(vc, "countermodel")],
            {vc["id"]: "countermodel"},
        )
        self.assertEqual(batch.exit_code, 1)
        self.assertTrue(batch.ok)

    def test_missing_or_extra_expected_vc_fails(self):
        vc = program_vc()
        batch = artifacts.aggregate_verdicts(
            [result_for(vc)],
            expected={vc["id"]: "proved", "vc:missing": "proved"},
            expected_vc_ids={vc["id"], "vc:extra"},
        )
        self.assertEqual(batch.exit_code, 2)
        self.assertFalse(batch.ok)
        self.assertTrue(batch.failures)

    def test_duplicate_and_invalid_results_fail(self):
        vc = program_vc()
        result = result_for(vc)
        duplicate = artifacts.aggregate_verdicts([result, copy.deepcopy(result)])
        self.assertEqual(duplicate.exit_code, 2)
        self.assertFalse(duplicate.ok)

        invalid = copy.deepcopy(result)
        invalid["status"] = "not-a-status"
        malformed = artifacts.aggregate_verdicts([invalid])
        self.assertEqual(malformed.exit_code, 2)
        self.assertFalse(malformed.ok)

    def test_expected_sequence_support(self):
        vc1 = program_vc()
        vc2 = copy.deepcopy(vc1)
        vc2["id"] = "vc:second"
        batch = artifacts.aggregate_verdicts(
            [result_for(vc1), result_for(vc2)],
            expected=["proved", "proved"],
        )
        self.assertEqual(batch.exit_code, 0)
        self.assertTrue(batch.ok)


class DemoRunnerTests(unittest.TestCase):
    def test_runner_has_no_python_z3_binding_import(self):
        source = (
            REPO_ROOT / "scripts" / "obs_hunt" / "run_all_demos.py"
        ).read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"(?m)^\s*(?:import\s+z3|from\s+z3\b)", source)
        )

    def test_incomplete_trace_fails_closed_before_solver_execution(self):
        vc = next(
            case.vc
            for case in demo.build_demo_cases()
            if case.name == "bounded_no_witness"
        )
        vc = copy.deepcopy(vc)
        vc["origin"]["complete"] = False
        solver = mock.Mock()
        solver.identity = copy.deepcopy(SOLVER)
        with tempfile.TemporaryDirectory() as directory:
            result = demo._solve_vc(solver, vc, Path(directory))
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "no_witness_within_bound")
        solver.run.assert_not_called()

    @unittest.skipUnless(
        Path(Z3_BINARY).is_file(),
        f"real Z3 executable not found at {Z3_BINARY}",
    )
    def test_solver_identity_includes_effective_timeout(self):
        solver = demo.Z3CLI(Z3_BINARY, timeout=7.5)
        self.assertEqual(solver.identity["timeout_seconds"], 7.5)

    @unittest.skipUnless(
        Path(Z3_BINARY).is_file(),
        f"real Z3 executable not found at {Z3_BINARY}",
    )
    def test_compiler_derived_slice_pair_is_solved_directly(self):
        guarded_vc, weakened_vc = compiler_slice_vcs()
        solver = demo.Z3CLI(Z3_BINARY, timeout=10)
        with tempfile.TemporaryDirectory() as directory:
            guarded_result = demo._solve_vc(
                solver,
                guarded_vc,
                Path(directory),
            )
            weakened_result = demo._solve_vc(
                solver,
                weakened_vc,
                Path(directory),
            )
        demo._assert_compiler_slice_results(
            guarded_vc,
            guarded_result,
            weakened_vc,
            weakened_result,
        )
        self.assertEqual(guarded_result["status"], "proved")
        self.assertEqual(weakened_result["status"], "countermodel")
        self.assertGreater(
            weakened_result["evidence"]["model"]["hi"],
            weakened_result["evidence"]["model"]["data_len"],
        )

    @unittest.skipUnless(
        Path(Z3_BINARY).is_file(),
        f"real Z3 executable not found at {Z3_BINARY}",
    )
    def test_kir_check_uses_live_compiler_and_direct_z3(self):
        lowered_vcs = compiler_lowered_vcs()
        calls: list[str] = []

        def invoke_compiler(source):
            calls.append(str(source))
            return {"live": True}

        fake_module = SimpleNamespace(
            invoke_compiler=invoke_compiler,
            lower_analysis=lambda report, source: SimpleNamespace(
                vcs=list(lowered_vcs),
                diagnostics=[],
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "tests" / "obs_hunt" / "fixtures"
            fixture.mkdir(parents=True)
            (fixture / "rfc12_contracts.keel").write_text(
                "fn slice_guarded() {}\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                demo,
                "_optional_module",
                return_value=(fake_module, True, ""),
            ), mock.patch.object(demo, "REPO_ROOT", root):
                solver = demo.Z3CLI(Z3_BINARY, timeout=10)
                check, compiler_vcs = demo._check_kir_vc(
                    solver,
                    root / "out",
                )
        self.assertTrue(check.ok, check.detail)
        self.assertEqual(calls, [str(fixture / "rfc12_contracts.keel")])
        self.assertEqual(compiler_vcs, lowered_vcs)
        self.assertEqual(len(compiler_vcs), 64)

    def test_integration_passes_compiler_vcs_to_backend_and_cli(self):
        lowered_vcs = compiler_lowered_vcs()
        expected = {
            vc["id"]: compiler_status(vc) for vc in lowered_vcs
        }
        check = demo.IntegrationCheck("kir_vc", True, True, True, "ok")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_check_trace_ingest",
            return_value=demo.IntegrationCheck("trace_ingest", False, False, True, ""),
        ), mock.patch.object(
            demo,
            "_check_kir_vc",
            return_value=(check, lowered_vcs),
        ), mock.patch.object(
            demo,
            "_check_vc_backends",
            return_value=(
                demo.IntegrationCheck(
                    "vc_backends",
                    True,
                    True,
                    True,
                    "ok",
                ),
                expected,
            ),
        ) as backends, mock.patch.object(
            demo,
            "_check_solver_runner",
            return_value=demo.IntegrationCheck("solver_runner", True, True, True, "ok"),
        ) as runner:
            solver = mock.Mock()
            checks = demo.run_integration_checks(
                [],
                solver,
                Path(directory),
            )
        self.assertEqual(len(checks), 4)
        self.assertIs(backends.call_args.args[3], lowered_vcs)
        self.assertIs(runner.call_args.args[3], lowered_vcs)
        self.assertIs(runner.call_args.args[4], expected)

    def test_backend_check_solves_compiler_vcs_and_emits_why3_goals(self):
        lowered_vcs = compiler_lowered_vcs()
        seen: list[tuple[str, str]] = []

        def check_vc(vc, out_dir, *, z3_path, timeout):
            status = compiler_status(vc)
            seen.append((vc["id"], status))
            return result_for(vc, status)

        def emit_why3(vc):
            return f"module CompilerVC\n  goal {vc['id']}: true\nend\n"

        fake_module = SimpleNamespace(
            check_vc=check_vc,
            emit_why3=emit_why3,
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_optional_module",
            return_value=(fake_module, True, ""),
        ):
            check, statuses = demo._check_vc_backends(
                [],
                mock.Mock(binary=Z3_BINARY, timeout=10),
                Path(directory),
                lowered_vcs,
            )
            goals = sorted(Path(directory).glob("compiler_vc_*.mlw"))
        self.assertTrue(check.ok, check.detail)
        self.assertEqual(len(seen), 128)
        self.assertEqual(
            {vc_id for vc_id, _ in seen},
            {vc["id"] for vc in lowered_vcs},
        )
        self.assertTrue(
            all(
                sum(seen_id == vc["id"] for seen_id, _ in seen) == 2
                for vc in lowered_vcs
            )
        )
        self.assertEqual(
            statuses,
            {vc["id"]: compiler_status(vc) for vc in lowered_vcs},
        )
        self.assertEqual(len(goals), 64)

    def test_backend_check_rejects_nondeterministic_compiler_verdicts(self):
        lowered_vcs = compiler_lowered_vcs(count=3)
        calls: dict[str, int] = {}

        def check_vc(vc, out_dir, *, z3_path, timeout):
            calls[vc["id"]] = calls.get(vc["id"], 0) + 1
            status = compiler_status(vc)
            if ".slice_weak:" in vc["id"] and calls[vc["id"]] > 1:
                status = "proved"
            return result_for(vc, status)

        fake_module = SimpleNamespace(
            check_vc=check_vc,
            emit_why3=lambda vc: f"module VC\n  goal {vc['id']}: true\nend\n",
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_optional_module",
            return_value=(fake_module, True, ""),
        ):
            check, statuses = demo._check_vc_backends(
                [],
                mock.Mock(binary=Z3_BINARY, timeout=10),
                Path(directory),
                lowered_vcs,
            )
        self.assertFalse(check.ok)
        self.assertEqual(statuses, {})
        self.assertIn("nondeterministic", check.detail)

    def test_solver_runner_checks_every_lowered_compiler_vc(self):
        lowered_vcs = compiler_lowered_vcs()
        expected = {
            vc["id"]: compiler_status(vc) for vc in lowered_vcs
        }
        seen: list[str] = []

        def run_case(solver, vc, case_dir, env):
            seen.append(vc["id"])
            status = expected[vc["id"]]
            process = SimpleNamespace(
                returncode=demo.VERDICT_EXIT_CODES[status],
                stderr="",
            )
            return process, [result_for(vc, status)]

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            demo,
            "_optional_module",
            return_value=(SimpleNamespace(), True, ""),
        ), mock.patch.object(
            demo,
            "_run_solver_runner_case",
            side_effect=run_case,
        ):
            check = demo._check_solver_runner(
                [],
                mock.Mock(binary=Z3_BINARY, timeout=10),
                Path(directory),
                lowered_vcs,
                expected,
            )
        self.assertTrue(check.ok, check.detail)
        self.assertEqual(seen, [vc["id"] for vc in lowered_vcs])

    @unittest.skipUnless(
        Path(Z3_BINARY).is_file(),
        f"real Z3 executable not found at {Z3_BINARY}",
    )
    def test_module_demo_passes_with_expected_verdicts(self):
        env = os.environ.copy()
        env["RFC12_Z3"] = Z3_BINARY
        process = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.obs_hunt.run_all_demos",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=90,
        )
        self.assertEqual(
            process.returncode,
            0,
            msg=f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}",
        )
        report = json.loads(process.stdout)
        actual = {case["name"]: case["actual"] for case in report["cases"]}
        self.assertEqual(
            actual,
            {
                "guarded_slice": "proved",
                "boundary_countermodel": "countermodel",
                "bounded_no_witness": "no_witness_within_bound",
                "bounded_witness": "witness",
            },
        )
        self.assertEqual(report["batch"]["exit_code"], 1)
        self.assertTrue(report["batch"]["ok"])
        self.assertEqual(
            {item["name"] for item in report["fail_closed_checks"]},
            {"empty_vc_set", "unknown_result", "smt_error"},
        )
        self.assertEqual(len(report["integrations"]), 4)

    @unittest.skipUnless(
        Path(Z3_BINARY).is_file(),
        f"real Z3 executable not found at {Z3_BINARY}",
    )
    def test_direct_script_entrypoint_passes(self):
        env = os.environ.copy()
        env["RFC12_Z3"] = Z3_BINARY
        script = REPO_ROOT / "scripts" / "obs_hunt" / "run_all_demos.py"
        process = subprocess.run(
            [sys.executable, str(script), "--skip-integration"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=90,
        )
        self.assertEqual(
            process.returncode,
            0,
            msg=f"stdout:\n{process.stdout}\nstderr:\n{process.stderr}",
        )
        self.assertIn("PASS in", process.stdout)
        self.assertIn("expected=countermodel", process.stdout)


if __name__ == "__main__":
    unittest.main()
