#!/usr/bin/env python3
"""Regression tests for FV-A0 soundness and frozen-format interoperability."""

from __future__ import annotations

import copy
import os
import unittest

from scripts.obs_hunt import proof_artifacts
from scripts.obs_hunt import vc_backends


Z3_PATH = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")
GOAL_ASSERTION = "rfc12_goal_negated"
SOLVER = {
    "binary": Z3_PATH,
    "version": "Z3 version 5.4.1 - 64 bit",
    "options": ["-smt2", "-in"],
    "timeout_seconds": 10.0,
}
GOAL = ["lt", ["v", "i"], ["v", "len"]]
DOUBLE_NEGATED_GOAL = ["not", ["not", GOAL]]
ASSUMPTION = ["le", ["int", "0"], ["v", "i"]]


def program_vc(vc_id: str, premises: list[dict], goal=GOAL) -> dict:
    return {
        "version": 1,
        "id": vc_id,
        "scope": "program",
        "profile": "QF_LIA",
        "origin": {
            "build_id": "test-build",
            "input_digest": "sha256:test-input",
        },
        "symbols": {"i": "Int", "len": "Int"},
        "premises": copy.deepcopy(premises),
        "goal": copy.deepcopy(goal),
        "bound": None,
    }


def backend_established_result(vc_id: str) -> dict:
    return {
        "version": 1,
        "vc_id": vc_id,
        "scope": "program",
        "status": "proved",
        "reason": "test proof",
        "evidence": {
            "feasibility": {"status": "sat"},
            "refutation": {"status": "unsat"},
            "unsat_core": {"includes_negated_goal": True},
        },
    }


def core_evidence(vc: dict, *, include_goal=True) -> dict:
    assertions = [
        f"rfc12_premise_{index}" for index in range(len(vc["premises"]))
    ]
    if include_goal:
        assertions.append(GOAL_ASSERTION)
    return {
        "assertions": assertions,
        "premise_ids": [premise["id"] for premise in vc["premises"]],
        "includes_negated_goal": include_goal,
        "minimal": False,
        "deletion_checks": [],
    }


def artifact_result(vc: dict) -> dict:
    return {
        "version": 1,
        "vc_id": vc["id"],
        "scope": vc["scope"],
        "status": "proved",
        "reason": "test proof",
        "evidence": {
            "solver": copy.deepcopy(SOLVER),
            "feasibility": {"status": "sat"},
            "refutation": {"status": "unsat"},
            "unsat_core": core_evidence(vc),
        },
    }


def build_artifact(vc: dict, dependencies=()) -> dict:
    return proof_artifacts.build_proof_artifact(
        vc,
        artifact_result(vc),
        dependencies=dependencies,
        prelude_digest="sha256:prelude",
        emitter_digest="sha256:emitter",
        solver=SOLVER,
    )


class DependencyPremiseSoundnessTests(unittest.TestCase):
    def circular_sibling_fixtures(self):
        goal_proof = program_vc(
            "proof:goal",
            [
                {
                    "id": "requires-double-negated",
                    "basis": "semantics",
                    "ref": "semantics:double-negated-goal",
                    "expr": DOUBLE_NEGATED_GOAL,
                }
            ],
            goal=GOAL,
        )
        negated_proof = program_vc(
            "proof:negated",
            [
                {
                    "id": "requires-goal",
                    "basis": "semantics",
                    "ref": "semantics:goal",
                    "expr": GOAL,
                }
            ],
            goal=DOUBLE_NEGATED_GOAL,
        )
        parent = program_vc(
            "proof:parent",
            [
                {
                    "id": "goal",
                    "basis": "proved",
                    "ref": goal_proof["id"],
                    "expr": GOAL,
                },
                {
                    "id": "negated",
                    "basis": "proved",
                    "ref": negated_proof["id"],
                    "expr": DOUBLE_NEGATED_GOAL,
                },
            ],
            goal=GOAL,
        )
        registry = {
            vc["id"]: {
                "vc": vc,
                "result": backend_established_result(vc["id"]),
            }
            for vc in (goal_proof, negated_proof)
        }
        dependencies = [
            {
                "id": vc["id"],
                "artifact": build_artifact(vc),
            }
            for vc in (goal_proof, negated_proof)
        ]
        return parent, registry, dependencies

    def test_backend_rejects_circular_sibling_proved_premises(self):
        parent, registry, _ = self.circular_sibling_fixtures()
        with self.assertRaisesRegex(
            vc_backends.VCValidationError,
            "unestablished '(?:semantics|proved)' premise",
        ):
            vc_backends.validate_vc(parent, proof_registry=registry)

    def test_artifact_rejects_circular_sibling_proved_premises(self):
        parent, _, dependencies = self.circular_sibling_fixtures()
        with self.assertRaisesRegex(
            proof_artifacts.ContractValidationError,
            "unestablished '(?:semantics|proved)' assumption",
        ):
            build_artifact(parent, dependencies)

    def test_sibling_proofs_resolve_after_a_trusted_seed(self):
        parent, registry, dependencies = self.circular_sibling_fixtures()
        parent["premises"].append(
            {
                "id": "trusted-goal",
                "basis": "contract",
                "ref": "contract:goal",
                "expr": GOAL,
            }
        )

        checked = vc_backends.validate_vc(parent, proof_registry=registry)
        self.assertEqual(checked.id, parent["id"])
        artifact = build_artifact(parent, dependencies)
        self.assertEqual(artifact["vc"], parent)

    def test_backend_rejects_unestablished_trusted_assumptions(self):
        for basis in ("semantics", "path", "contract"):
            with self.subTest(basis=basis):
                dependency = program_vc(
                    f"dep:{basis}",
                    [
                        {
                            "id": "required",
                            "basis": basis,
                            "ref": f"{basis}:nonnegative",
                            "expr": ASSUMPTION,
                        }
                    ],
                )
                registry = {
                    dependency["id"]: {
                        "vc": dependency,
                        "result": backend_established_result(dependency["id"]),
                    }
                }
                consumer = program_vc(
                    f"consumer:{basis}",
                    [
                        {
                            "id": "dependency",
                            "basis": "proved",
                            "ref": dependency["id"],
                            "expr": GOAL,
                        }
                    ],
                )
                with self.assertRaisesRegex(
                    vc_backends.VCValidationError,
                    f"unestablished '{basis}' premise",
                ):
                    vc_backends.validate_vc(consumer, proof_registry=registry)

                consumer["premises"].append(
                    {
                        "id": "context",
                        "basis": basis,
                        "ref": f"{basis}:nonnegative",
                        "expr": ASSUMPTION,
                    }
                )
                checked = vc_backends.validate_vc(
                    consumer,
                    proof_registry=registry,
                )
                self.assertEqual(checked.id, consumer["id"])

    def test_backend_accepts_conjunctive_context_entailment(self):
        dependency = program_vc(
            "dep:conjunction",
            [
                {
                    "id": "required",
                    "basis": "semantics",
                    "ref": "semantics:nonnegative",
                    "expr": ASSUMPTION,
                }
            ],
        )
        registry = {
            dependency["id"]: {
                "vc": dependency,
                "result": backend_established_result(dependency["id"]),
            }
        }
        consumer = program_vc(
            "consumer:conjunction",
            [
                {
                    "id": "dependency",
                    "basis": "proved",
                    "ref": dependency["id"],
                    "expr": GOAL,
                },
                {
                    "id": "context",
                    "basis": "semantics",
                    "ref": "semantics:combined",
                    "expr": ["and", ASSUMPTION, ["le", ["v", "i"], ["v", "len"]]],
                },
            ],
        )
        checked = vc_backends.validate_vc(consumer, proof_registry=registry)
        self.assertEqual(checked.premises[1].basis, "semantics")

    def test_backend_requires_transitive_proved_premise(self):
        inner = program_vc("proof:inner", [])
        inner["goal"] = copy.deepcopy(ASSUMPTION)
        outer = program_vc(
            "proof:outer",
            [
                {
                    "id": "inner",
                    "basis": "proved",
                    "ref": inner["id"],
                    "expr": ASSUMPTION,
                }
            ],
        )
        registry = {
            inner["id"]: {
                "vc": inner,
                "result": backend_established_result(inner["id"]),
            },
            outer["id"]: {
                "vc": outer,
                "result": backend_established_result(outer["id"]),
            },
        }
        consumer = program_vc(
            "proof:consumer",
            [
                {
                    "id": "outer",
                    "basis": "proved",
                    "ref": outer["id"],
                    "expr": GOAL,
                }
            ],
        )
        with self.assertRaisesRegex(
            vc_backends.VCValidationError,
            "unestablished 'proved' premise",
        ):
            vc_backends.validate_vc(consumer, proof_registry=registry)

        consumer["premises"].append(
            {
                "id": "inner",
                "basis": "proved",
                "ref": inner["id"],
                "expr": ASSUMPTION,
            }
        )
        checked = vc_backends.validate_vc(consumer, proof_registry=registry)
        self.assertEqual(
            [premise.basis for premise in checked.premises],
            ["proved", "proved"],
        )

    def test_backend_rejects_proof_assuming_its_own_goal(self):
        dependency = program_vc(
            "proof:self",
            [
                {
                    "id": "assumed-goal",
                    "basis": "semantics",
                    "ref": "semantics:goal",
                    "expr": GOAL,
                }
            ],
        )
        registry = {
            dependency["id"]: {
                "vc": dependency,
                "result": backend_established_result(dependency["id"]),
            }
        }
        consumer = program_vc(
            "proof:self-consumer",
            [
                {
                    "id": "dependency",
                    "basis": "proved",
                    "ref": dependency["id"],
                    "expr": GOAL,
                }
            ],
        )
        with self.assertRaisesRegex(
            vc_backends.VCValidationError,
            "unestablished 'semantics' premise",
        ):
            vc_backends.validate_vc(consumer, proof_registry=registry)

    def test_artifact_rejects_unestablished_trusted_assumptions(self):
        for basis in ("semantics", "path", "contract"):
            with self.subTest(basis=basis):
                dependency_vc = program_vc(
                    f"artifact:dep:{basis}",
                    [
                        {
                            "id": "required",
                            "basis": basis,
                            "ref": f"{basis}:nonnegative",
                            "expr": ASSUMPTION,
                        }
                    ],
                )
                dependency = {
                    "id": dependency_vc["id"],
                    "artifact": build_artifact(dependency_vc),
                }
                consumer_vc = program_vc(
                    f"artifact:consumer:{basis}",
                    [
                        {
                            "id": "dependency",
                            "basis": "proved",
                            "ref": dependency_vc["id"],
                            "expr": GOAL,
                        }
                    ],
                )
                with self.assertRaisesRegex(
                    proof_artifacts.ContractValidationError,
                    f"unestablished '{basis}' assumption",
                ):
                    build_artifact(consumer_vc, [dependency])

                consumer_vc["premises"].append(
                    {
                        "id": "context",
                        "basis": basis,
                        "ref": f"{basis}:nonnegative",
                        "expr": ASSUMPTION,
                    }
                )
                artifact = build_artifact(consumer_vc, [dependency])
                self.assertEqual(artifact["vc"], consumer_vc)

    def test_artifact_requires_transitive_proved_premise(self):
        inner_vc = program_vc("artifact:proof:inner", [])
        inner_vc["goal"] = copy.deepcopy(ASSUMPTION)
        inner_artifact = {
            "id": inner_vc["id"],
            "artifact": build_artifact(inner_vc),
        }

        outer_vc = program_vc(
            "artifact:proof:outer",
            [
                {
                    "id": "inner",
                    "basis": "proved",
                    "ref": inner_vc["id"],
                    "expr": ASSUMPTION,
                }
            ],
        )
        outer_artifact = {
            "id": outer_vc["id"],
            "artifact": build_artifact(outer_vc, [inner_artifact]),
        }

        consumer_vc = program_vc(
            "artifact:proof:consumer",
            [
                {
                    "id": "outer",
                    "basis": "proved",
                    "ref": outer_vc["id"],
                    "expr": GOAL,
                }
            ],
        )
        with self.assertRaisesRegex(
            proof_artifacts.ContractValidationError,
            "unestablished 'proved' assumption",
        ):
            build_artifact(consumer_vc, [outer_artifact])

        consumer_vc["premises"].append(
            {
                "id": "inner",
                "basis": "proved",
                "ref": inner_vc["id"],
                "expr": ASSUMPTION,
            }
        )
        artifact = build_artifact(
            consumer_vc,
            [outer_artifact, inner_artifact],
        )
        self.assertEqual(artifact["vc"], consumer_vc)


if __name__ == "__main__":
    unittest.main()
