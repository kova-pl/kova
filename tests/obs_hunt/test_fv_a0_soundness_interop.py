#!/usr/bin/env python3
"""Regression tests for FV-A0 soundness and frozen-format interoperability."""

from __future__ import annotations

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

from scripts.obs_hunt import proof_artifacts
from scripts.obs_hunt import solver_runner
from scripts.obs_hunt import vc_backends
from scripts.obs_hunt.predictive_concurrency_hunter import hunt_concurrency


REPO_ROOT = Path(__file__).resolve().parents[2]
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


def trace_vc(complete=True) -> dict:
    origin = {
        "build_id": "test-build",
        "input_digest": "sha256:test-trace",
    }
    if complete is not None:
        origin["complete"] = complete
    return {
        "version": 1,
        "id": "vc:trace:incomplete",
        "scope": "trace",
        "profile": "QF_LIA",
        "origin": origin,
        "symbols": {"step_0": "Int"},
        "premises": [
            {
                "id": "p0",
                "basis": "observation",
                "ref": "event:0",
                "expr": ["le", ["int", "0"], ["v", "step_0"]],
            }
        ],
        "goal": ["lt", ["v", "step_0"], ["int", "1"]],
        "bound": {"max_steps": 1, "timeout_ms": 1000},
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


def event(event_id, task, seq, kind, obj=None, peer=None):
    return {
        "id": event_id,
        "task": task,
        "seq": seq,
        "kind": kind,
        "object": obj,
        "peer": peer,
        "source": None,
    }


def trace(*events, complete=True):
    return {
        "version": 1,
        "producer": "synthetic",
        "producer_version": "1",
        "build_id": "test-build",
        "complete": complete,
        "events": list(events),
    }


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
        registry = {vc["id"]: build_artifact(vc) for vc in (goal_proof, negated_proof)}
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

    def test_registry_requires_an_intact_artifact_for_the_registered_obligation(self):
        child = program_vc("lemma", [], goal=GOAL)
        artifact = build_artifact(child)
        parent = program_vc("consumer", [
            {"id": "use", "ref": "lemma", "basis": "proved", "expr": GOAL}
        ])
        entry = {"vc": child, "result": artifact["result"]}
        unrelated = build_artifact(program_vc("lemma", [], goal=["bool", True]))
        damaged = {**artifact, "payload_digest": "0" * 64}
        for invalid in (entry, {**entry, "artifact": unrelated},
                        {**entry, "artifact": damaged},
                        {**entry, "artifact": artifact, "result": {}}):
            with self.subTest(invalid=invalid), self.assertRaises(vc_backends.VCValidationError):
                vc_backends.validate_vc(parent, proof_registry={"lemma": invalid})
        vc_backends.validate_vc(parent, proof_registry={"lemma": {**entry, "artifact": artifact}})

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
                    dependency["id"]: build_artifact(dependency)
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
            dependency["id"]: build_artifact(dependency)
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
        inner_artifact = build_artifact(inner)
        registry = {
            inner["id"]: inner_artifact,
            outer["id"]: build_artifact(outer, [{"id": inner["id"], "artifact": inner_artifact}]),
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
            dependency["id"]: build_artifact(dependency)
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

    def test_artifact_requires_matching_sorts_for_assumption_variables(self):
        goal = ["v", "b"]
        guards = [
            {
                "id": x + y,
                "basis": "path",
                "ref": "guard:" + x + y,
                "expr": ["or", goal, ["not", ["eq", ["v", x], ["v", y]]]],
            }
            for x, y in (("x", "y"), ("y", "z"), ("x", "z"))
        ]
        child = program_vc("child", guards, goal)
        child["symbols"] = dict.fromkeys(("b", "x", "y", "z"), "Bool")
        dependency = {"id": "child", "artifact": build_artifact(child)}
        parent = program_vc("parent", guards + [
            {"id": "lemma", "ref": "child", "basis": "proved", "expr": goal}
        ], goal)
        parent["symbols"] = {**child["symbols"], "unused": "Int"}
        build_artifact(parent, [dependency])

        # Three distinct values are possible for Int but impossible for Bool.
        parent["symbols"].update(dict.fromkeys(("x", "y", "z"), "Int"))
        with self.assertRaisesRegex(
            proof_artifacts.ContractValidationError, "unestablished 'path' assumption"
        ):
            build_artifact(parent, [dependency])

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


class ResultArtifactPublicationTests(unittest.TestCase):
    def setUp(self):
        vc = program_vc("result-publication", [], goal=["bool", True])
        self.result = artifact_result(vc)
        self.result["evidence"].update(
            vc="vc.json",
            manifest="verdict/manifest.json",
            result="verdict/result.json",
        )
        self.profile = vc["profile"]

    def publish(self, root, result):
        vc_backends.write_result_artifacts(result, root, self.profile, {"z3": SOLVER})

    def test_verdict_is_published_in_one_rename(self):
        rename_path = Path.rename
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)

            def observe_rename(path, destination):
                self.assertEqual(destination, root / "verdict")
                self.assertFalse(destination.exists())
                self.assertCountEqual(
                    (record.name for record in path.iterdir()),
                    ["manifest.json", "result.json"],
                )
                return rename_path(path, destination)

            with mock.patch.object(Path, "rename", autospec=True, side_effect=observe_rename) as rename:
                self.publish(root, self.result)
            rename.assert_called_once()

            manifest_path = root / self.result["evidence"]["manifest"]
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["result"], self.result["evidence"]["result"])
            self.assertEqual(manifest["reason"], self.result["reason"])
            result_path = root / manifest["result"]
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8")), self.result)

            with self.assertRaises(OSError):
                self.publish(root, {**self.result, "reason": "replacement verdict"})
            self.assertEqual(json.loads(manifest_path.read_text(encoding="utf-8")), manifest)
            self.assertEqual(json.loads(result_path.read_text(encoding="utf-8")), self.result)

    def test_publication_failure_preserves_previous_verdict_without_restore(self):
        write_text = Path.write_text
        rename_path = Path.rename

        for failure in ("write", "rename"):
            for existing in (False, True):
                with self.subTest(failure=failure, existing=existing), tempfile.TemporaryDirectory() as tempdir:
                    root = Path(tempdir)
                    verdict_dir = root / "verdict"
                    if existing:
                        self.publish(root, {**self.result, "reason": "previous verdict"})
                    previous = {path: path.read_bytes() for path in verdict_dir.glob("*.json")}

                    def write_record(path, data, **kwargs):
                        if failure == "write" and path.name == "result.json":
                            write_text(path, data[:20], **kwargs)
                            raise OSError("injected result write failure")
                        return write_text(path, data, **kwargs)

                    def rename_verdict(path, destination):
                        if failure == "rename" and destination == verdict_dir:
                            self.assertEqual(
                                {record: record.read_bytes() for record in verdict_dir.glob("*.json")},
                                previous,
                            )
                            raise OSError("injected result rename failure")
                        return rename_path(path, destination)

                    with (
                        mock.patch.object(Path, "write_text", write_record),
                        mock.patch.object(Path, "rename", rename_verdict),
                        mock.patch.object(
                            Path, "replace", side_effect=OSError("injected manifest restore failure"),
                        ) as restore,
                        self.assertRaisesRegex(OSError, f"injected result {failure} failure"),
                    ):
                        self.publish(root, self.result)
                    restore.assert_not_called()
                    self.assertCountEqual(root.iterdir(), [verdict_dir] if existing else [])
                    self.assertEqual(
                        {path: path.read_bytes() for path in verdict_dir.glob("*.json")},
                        previous,
                    )


@unittest.skipUnless(Path(Z3_PATH).is_file(), f"real Z3 CLI not found at {Z3_PATH}")
class FrozenFormatInteropTests(unittest.TestCase):
    def test_infeasible_full_capture_leaves_wait_candidates_inconclusive(self):
        lock = "lock:L@1"
        records = [
            event("a-acquire", "a", 0, "lock_acquire", lock),
            event("a-request", "a", 1, "lock_request", lock),
            event("b-acquire", "b", 0, "lock_acquire", lock),
            event("b-request", "b", 1, "lock_request", lock),
        ]
        reports = hunt_concurrency(trace(*records))
        self.assertEqual(len(reports), 2)
        self.assertEqual(len({report["vc"]["id"] for report in reports}), 2)
        for report in reports:
            vc, result = report["vc"], report["result"]
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["reason"], "infeasible_capture_premises")
            proof_artifacts.validate_result_evidence(result, vc)
            capture = result["evidence"]["capture_feasibility"]
            full_vc = capture["vc"]
            self.assertEqual(capture["vc_id"], full_vc["id"])
            self.assertNotEqual(full_vc["id"], vc["id"])
            self.assertEqual(full_vc["origin"]["focus_event_ids"], [])
            self.assertEqual(full_vc["goal"], ["bool", True])

        # Exercise the public validator on the outer report after a JSON round trip.
        outer = json.loads(json.dumps(reports[0], sort_keys=True))
        vc, result = outer["vc"], outer["result"]
        proof_artifacts.validate_result_evidence(result, vc)
        capture = result["evidence"]["capture_feasibility"]
        replacement = copy.deepcopy(capture["vc"])
        for premise in replacement["premises"]:
            premise["expr"] = ["bool", True]
        replacement["id"] = proof_artifacts.predictive_vc_id("schedule", replacement)
        with tempfile.TemporaryDirectory() as tempdir:
            replacement_result = vc_backends.check_vc(replacement, tempdir, z3_path=Z3_PATH)
        self.assertEqual(replacement_result["status"], "no_witness_within_bound")
        self.assertEqual(replacement_result["evidence"]["feasibility"]["status"], "sat")
        for capture_id, error_field in (
            (capture["vc_id"], "vc_id"),
            (replacement["id"], "queries"),
        ):
            forged_capture = {**capture, "vc": replacement, "vc_id": capture_id}
            with self.subTest(capture_id=capture_id), self.assertRaisesRegex(
                proof_artifacts.ContractValidationError,
                rf"capture_feasibility\.{error_field}:",
            ):
                proof_artifacts.validate_result_evidence(
                    {**result, "evidence": {"capture_feasibility": forged_capture}}, vc,
                )

        other, *_ = hunt_concurrency(dict(trace(*records), build_id="other-build"))
        other_input, *_ = hunt_concurrency(trace(*records), input_digest="0" * 64)
        other_bound, *_ = hunt_concurrency(trace(*records), max_events=65)
        wrong_core = {**capture["unsat_core"], "premise_ids": ["not-a-premise"]}
        feasibility_run, core_run = capture["transcript"]
        for invalid in (
            {},
            {"capture_feasibility": {key: value for key, value in capture.items() if key != "vc_id"}},
            {"capture_feasibility": other["result"]["evidence"]["capture_feasibility"]},
            {"capture_feasibility": other_input["result"]["evidence"]["capture_feasibility"]},
            {"capture_feasibility": other_bound["result"]["evidence"]["capture_feasibility"]},
            {"capture_feasibility": {**capture, "vc": vc}},
            {"capture_feasibility": {**capture, "feasibility": {"status": "sat"}}},
            {"capture_feasibility": {**capture, "unsat_core": wrong_core}},
            {"capture_feasibility": {**capture, "solver": {}}},
            {"capture_feasibility": {**capture, "transcript": [
                {**feasibility_run, "stdout": "sat\n"}, core_run,
            ]}},
            {"capture_feasibility": {**capture, "transcript": [
                feasibility_run, {**core_run, "stdout": "unsat\n(a999)\n"},
            ]}},
        ):
            with self.subTest(evidence=invalid), self.assertRaises(proof_artifacts.ContractValidationError):
                proof_artifacts.validate_result_evidence({**result, "evidence": invalid}, vc)

    def test_hunt_no_witness_core_validates_and_round_trips_json(self):
        channel = "channel:7@1"
        send = event("send", "sender", 0, "channel_send", channel)
        sync = event("sync", "closer", 0, "sync", peer="send")
        close = event("close", "closer", 1, "channel_close", channel)
        unrelated = event("unrelated", "other", 0, "note")
        report, = hunt_concurrency(trace(send, sync, close, unrelated))
        vc, result = report["vc"], report["result"]

        self.assertEqual(result["status"], "no_witness_within_bound")
        core = result["evidence"]["unsat_core"]
        self.assertIsInstance(core, dict)
        self.assertEqual(
            set(core),
            {
                "assertions",
                "premise_ids",
                "includes_negated_goal",
                "minimal",
                "deletion_checks",
            },
        )
        self.assertTrue(core["includes_negated_goal"])
        self.assertIn(GOAL_ASSERTION, core["assertions"])
        self.assertIn("negated_goal", core)

        proof_artifacts.validate_result_evidence(result, vc)
        decoded = json.loads(json.dumps(result))
        proof_artifacts.validate_result_evidence(decoded, vc)

        with tempfile.TemporaryDirectory() as tempdir:
            cache = proof_artifacts.ProofCache(
                tempdir,
                prelude_digest="sha256:prelude",
                emitter_digest="sha256:emitter",
                solver=result["evidence"]["solver"],
            )
            artifact = cache.put(vc, result)
            self.assertIsNotNone(artifact)
            self.assertIsNotNone(cache.get(vc))

    def test_solver_runner_result_validates_and_enters_proof_cache(self):
        vc = program_vc(
            "vc:runner:interop",
            [
                {
                    "id": "p0",
                    "basis": "path",
                    "ref": "guard",
                    "expr": ASSUMPTION,
                }
            ],
            goal=ASSUMPTION,
        )
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            vc_path = root / "vc.json"
            vc_path.write_text(json.dumps(vc), encoding="utf-8")
            env = os.environ.copy()
            env["RFC12_Z3"] = Z3_PATH
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.obs_hunt.solver_runner",
                    "--vc",
                    str(vc_path),
                    "--out",
                    str(root / "out"),
                    "--no-differential",
                ],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, msg=completed.stderr)
            result = json.loads(completed.stdout)
            self.assertEqual(result["status"], "proved")
            proof_artifacts.validate_result_evidence(result, vc)

            cache = proof_artifacts.ProofCache(
                root / "cache",
                prelude_digest="sha256:prelude",
                emitter_digest="sha256:emitter",
                solver=result["evidence"]["solver"],
            )
            self.assertIsNotNone(cache.put(vc, result))

    def test_direct_backend_checks_solver_version_before_publication(self):
        vc = program_vc("empty-version", [], goal=["bool", True])
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            tools = vc_backends.discover_tools(Z3_PATH)
            tools["z3"]["version"] = " "
            writes = []
            write_text = Path.write_text

            def observe(path, data, **kwargs):
                if path.name in {"result.json", "manifest.json"}:
                    writes.append((path.name, json.loads(data)["status"]))
                return write_text(path, data, **kwargs)

            with mock.patch.object(Path, "write_text", observe):
                result = vc_backends.check_vc(vc, root, tools=tools)
            self.assertIn("solver.version", result["reason"])
            self.assertEqual(result["status"], "error")
            self.assertCountEqual(writes, [("result.json", "error"), ("manifest.json", "error")])
            proof_artifacts.validate_result_evidence(result, vc)

    def test_direct_backend_leaves_no_result_after_manifest_write_failure(self):
        vc = program_vc("manifest-write-failure", [], goal=["bool", True])
        write_text = Path.write_text

        def fail_manifest(path, data, **kwargs):
            if path.name == "manifest.json":
                self.assertEqual(json.loads(data)["status"], "proved")
                write_text(path, data[:20], **kwargs)
                raise OSError("injected manifest write failure")
            return write_text(path, data, **kwargs)

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            with mock.patch.object(Path, "write_text", fail_manifest):
                with self.assertRaisesRegex(OSError, "injected manifest write failure"):
                    vc_backends.check_vc(vc, root, z3_path=Z3_PATH)
            self.assertEqual(list(root.rglob("result.json")), [])
            self.assertEqual(list(root.rglob("manifest.json")), [])

    def test_runner_publishes_only_final_verdict_after_contract_rejection(self):
        vc = program_vc("vc:runner:rejected-result", [], goal=["bool", True])

        def check_with_missing_refutation(*args, **kwargs):
            result = vc_backends.check_vc(*args, **kwargs)
            self.assertEqual(result["status"], "proved")
            for key in ("manifest", "result"):
                self.assertFalse((out / result["evidence"][key]).exists())
            result["evidence"].pop("refutation")
            return result

        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            vc_path = root / "vc.json"
            vc_path.write_text(json.dumps(vc), encoding="utf-8")
            out = root / "out"
            stdout = io.StringIO()
            with mock.patch.object(
                solver_runner, "check_vc", side_effect=check_with_missing_refutation
            ), redirect_stdout(stdout):
                exit_code = solver_runner.main([
                    "--vc", str(vc_path), "--out", str(out), "--z3", Z3_PATH,
                    "--no-differential",
                ])

            self.assertEqual(exit_code, 3)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["status"], "error")
            self.assertIn("refutation", result["reason"])
            evidence = result["evidence"]

            def read_record(path):
                return json.loads((out / path).read_text(encoding="utf-8"))

            self.assertEqual(read_record(evidence["result"]), result)
            self.assertEqual(read_record("result.json"), result)
            self.assertEqual(read_record("results.json"), [result])
            manifest = read_record(evidence["manifest"])
            self.assertEqual(manifest["status"], "error")
            self.assertEqual(manifest["reason"], result["reason"])
            batch_record, = read_record("manifest.json")["results"]
            self.assertEqual(batch_record["status"], "error")
            self.assertEqual(read_record(batch_record["path"]), result)


class BackendContractGateTests(unittest.TestCase):
    def test_raw_and_typed_proved_premises_require_resolution_before_solving(self):
        raw = program_vc("consumer", [])
        typed = vc_backends.validate_vc(raw)
        raw["premises"].append({
            "id": "lemma", "basis": "proved", "ref": "missing", "expr": GOAL,
        })
        typed = replace(typed, premises=(
            vc_backends.Premise("lemma", "proved", "missing", typed.goal),
        ))
        for vc in (raw, typed):
            with self.subTest(vc=vc), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.object(vc_backends, "discover_tools") as discover:
                    result = vc_backends.check_vc(vc, tempdir)
                self.assertEqual(result["status"], "error")
                self.assertIn("unresolved", result["reason"])
                discover.assert_not_called()
                self.assertEqual(list(Path(tempdir).iterdir()), [])

    def test_program_contract_rejection_precedes_solving_and_artifact_writes(self):
        for origin in ({}, {
            "build_id": "test-build",
            "input_digest": "sha256:test-input",
            "operation_ids": ["op:1", "op:1"],
        }):
            with self.subTest(origin=origin), tempfile.TemporaryDirectory() as tempdir:
                vc = program_vc("vc:program:invalid-origin", [], goal=["bool", True])
                vc["origin"] = origin
                with mock.patch.object(vc_backends, "discover_tools") as discover:
                    result = vc_backends.check_vc(vc, tempdir)
                discover.assert_not_called()
                self.assertEqual(list(Path(tempdir).iterdir()), [])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["evidence"]["kind"], "validation")
                proof_artifacts.validate_result_v1(result)


class IncompleteTraceGateTests(unittest.TestCase):
    def test_check_vc_fails_closed_before_solver_execution(self):
        vc = trace_vc(complete=False)
        with tempfile.TemporaryDirectory() as tempdir:
            result = vc_backends.check_vc(
                vc,
                tempdir,
                z3_path="/nonexistent/z3",
            )
            self.assertEqual(
                list(Path(tempdir).iterdir()),
                [],
            )
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["reason"], "missing_trace_evidence")
        self.assertEqual(vc_backends.result_exit_code(result), 3)
        proof_artifacts.validate_result_v1(result)

    def test_invalid_trace_completeness_fails_before_solver_execution(self):
        missing = trace_vc(complete=None)
        missing["goal"] = ["bool", True]
        prevalidated = replace(vc_backends.validate_vc(trace_vc()), origin=missing["origin"])
        for vc in (missing, trace_vc(complete=1), prevalidated):
            with self.subTest(vc=vc), tempfile.TemporaryDirectory() as tempdir:
                with mock.patch.object(vc_backends, "discover_tools") as discover:
                    result = vc_backends.check_vc(vc, tempdir)
                discover.assert_not_called()
                self.assertEqual(list(Path(tempdir).iterdir()), [])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["scope"], "trace")
                self.assertEqual(result["evidence"]["kind"], "validation")
                self.assertIn("origin.complete", result["evidence"]["errors"][0]["path"])
                self.assertEqual(vc_backends.result_exit_code(result), 2)
                proof_artifacts.validate_result_v1(result)


if __name__ == "__main__":
    unittest.main()
