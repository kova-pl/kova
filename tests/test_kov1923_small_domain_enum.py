#!/usr/bin/env python3
"""Independent bounded enumeration and mutation-killing tests for KOV-1923."""
from __future__ import annotations

import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.fv_verify import small_domain_enum as sde


BASELINES = ROOT / "tests" / "fixtures" / "bmc_small_domain"
CLI = ROOT / "tools" / "fv_verify" / "small_domain_enum.py"


class SmallDomainEnumTests(unittest.TestCase):
    maxDiff = None

    def test_frozen_baselines_match_and_include_provenance(self) -> None:
        self.assertEqual(sde.check_baselines(), [])
        self.assertEqual(set(sde.MODEL_NAMES), {"counter", "capacity_1_pool", "early_termination_graph"})
        for name, model in sde.MODELS.items():
            path = BASELINES / f"{name}.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema"], sde.SCHEMA)
            self.assertEqual(document["model"]["name"], name)
            self.assertEqual(document["check"]["kind"], "explicit_bounded_enumeration")
            self.assertEqual(document["check"]["solver"], "none")
            self.assertEqual(document["check"]["proof_scope"], "bounded_only")
            self.assertFalse(document["check"]["is_unbounded_proof"])
            self.assertEqual(document["check"]["disclaimer"], sde.DISCLAIMER)
            self.assertEqual(document["model"]["max_depth"], model.max_depth)
            self.assertEqual([item["depth"] for item in document["observation"]["depths"]],
                             list(range(model.max_depth + 1)))

    def test_deterministic_enumeration_and_depth_frontiers(self) -> None:
        expected = {
            "counter": (4, 5, [(1, 1), (2, 2), (3, 2), (4, 0)]),
            "capacity_1_pool": (3, 3, [(1, 1), (2, 1), (3, 1), (3, 0)]),
            "early_termination_graph": (5, 4, [(1, 1), (2, 2), (4, 1), (5, 0)]),
        }
        for name, model in sde.MODELS.items():
            first = sde.build_document(model)
            second = sde.build_document(model)
            self.assertEqual(first, second)
            observation = first["observation"]
            states, edges, depth_counts = expected[name]
            self.assertEqual(observation["counts"]["reachable_state_count"], states)
            self.assertEqual(observation["counts"]["edge_count"], edges)
            self.assertEqual(
                [(len(level["reachable_states"]), len(level["edges"]))
                 for level in observation["depths"]],
                depth_counts,
            )
            for level in observation["depths"]:
                self.assertEqual(
                    level["edges"],
                    sorted(level["edges"], key=lambda edge: sde.canonical_json(edge)),
                )

    def test_shortest_traces_and_safe_baselines(self) -> None:
        counter = sde.build_document(sde.MODELS["counter"])["observation"]
        below = next(item for item in counter["safety_properties"] if item["id"] == "count_below_three")
        self.assertEqual(below["status"], "violated")
        self.assertEqual(below["first_failure_depth"], 3)
        self.assertEqual(
            [edge["to"]["count"] for edge in below["trace"]["edges"]],
            [1, 2, 3],
        )
        self.assertEqual(
            next(item for item in counter["safety_properties"] if item["id"] == "count_nonnegative")["status"],
            "safe_within_bound",
        )

        pool = sde.build_document(sde.MODELS["capacity_1_pool"])["observation"]
        idle = next(item for item in pool["safety_properties"] if item["id"] == "no_idle_waiter")
        self.assertEqual(idle["status"], "violated")
        self.assertEqual(idle["first_failure_depth"], 1)
        self.assertEqual(
            [(edge["from"], edge["to"]) for edge in idle["trace"]["edges"]],
            [({"used": 0, "waiters": 0}, {"used": 0, "waiters": 1})],
        )
        self.assertEqual(
            next(item for item in pool["safety_properties"] if item["id"] == "capacity_bounds")["status"],
            "safe_within_bound",
        )

        graph = sde.build_document(sde.MODELS["early_termination_graph"])["observation"]
        barrier = next(item for item in graph["safety_properties"] if item["id"] == "completion_barrier")
        self.assertEqual(barrier["status"], "violated")
        self.assertEqual(barrier["first_failure_depth"], 2)
        self.assertEqual(
            [edge["from"] for edge in barrier["trace"]["edges"]],
            [{"done": 0, "phase": 0}, {"done": 0, "phase": 1}],
        )
        self.assertEqual(
            next(item for item in graph["safety_properties"] if item["id"] == "phase_bounds")["status"],
            "safe_within_bound",
        )

        completed = next(
            item for item in graph["witness_properties"] if item["id"] == "completed"
        )
        self.assertEqual(completed["status"], "reachable")
        self.assertEqual(completed["trace"]["edge_count"], 3)
        self.assertEqual(completed["trace"]["states"][-1], {"done": 1, "phase": 3})

    def test_missing_state_update_mutation_is_killed(self) -> None:
        for name, model in sde.MODELS.items():
            mutation = next(item for item in model.mutations if item.kind == "missing_state_update")
            document = sde.build_document(model)
            evidence = next(item for item in document["mutation_kills"] if item["id"] == mutation.id)
            self.assertTrue(evidence["killed"], evidence)
            self.assertEqual(
                evidence["baseline_sha256"],
                sde._digest(document["observation"]),
            )
            self.assertNotEqual(evidence["mutant_sha256"], evidence["baseline_sha256"])
            self.assertGreaterEqual(len(evidence["difference_paths"]), 2)
            self.assertTrue(
                any("edge_count" in path or "reachable_state_count" in path
                    for path in evidence["difference_paths"]),
                evidence,
            )

    def test_missing_guard_mutation_adds_unguarded_edges(self) -> None:
        for name, model in sde.MODELS.items():
            mutation = next(item for item in model.mutations if item.kind == "missing_guard")
            mutant = sde.apply_mutation(model, mutation)
            observation = sde.enumerate_model(mutant, allow_empty_initial=True)
            baseline = sde.build_document(model)["observation"]
            self.assertGreater(
                observation["counts"]["edge_count"],
                baseline["counts"]["edge_count"],
                f"{name}: missing guard should enable additional edges",
            )
            document = sde.build_document(model)
            evidence = next(item for item in document["mutation_kills"] if item["id"] == mutation.id)
            self.assertTrue(evidence["killed"], evidence)
            self.assertNotEqual(evidence["mutant_sha256"], evidence["baseline_sha256"])
            self.assertTrue(
                any("edges" in path for path in evidence["difference_paths"]),
                evidence,
            )

    def test_empty_initial_state_mutation_is_killed(self) -> None:
        for name, model in sde.MODELS.items():
            mutation = next(item for item in model.mutations if item.kind == "empty_initial_state_set")
            document = sde.build_document(model)
            evidence = next(item for item in document["mutation_kills"] if item["id"] == mutation.id)
            self.assertTrue(evidence["killed"], evidence)
            self.assertEqual(evidence["mutant_counts"]["initial_state_count"], 0)
            self.assertEqual(evidence["mutant_counts"]["reachable_state_count"], 0)
            self.assertEqual(evidence["mutant_counts"]["edge_count"], 0)
            self.assertNotEqual(evidence["mutant_sha256"], evidence["baseline_sha256"])
            self.assertTrue(
                any("initial_state_count" in path for path in evidence["difference_paths"]),
                evidence,
            )

    def test_oracle_rejects_a_surviving_mutation(self) -> None:
        model = sde.MODELS["counter"]
        target = next(t for t in model.transitions if t.id == "decrement_positive_guarded")
        identity_target = replace(target, update=lambda state: state,
                                  update_text="count := count")
        identity_model = replace(
            model,
            transitions=tuple(identity_target if t.id == target.id else t
                              for t in model.transitions),
        )
        survivor = sde.Mutation("survivor:identity", "missing_state_update", target.id)
        observation = sde.enumerate_model(identity_model)
        # Replacing an already-identity update produces an identical observation,
        # so the oracle must fail closed instead of recording a synthetic kill.
        self.assertEqual(sde._differences({"a": [1]}, {"a": [1]}), [])
        with self.assertRaises(sde.OracleError):
            sde._mutation_evidence(identity_model, observation, survivor)

    def test_validation_rejects_invalid_domains_and_transitions(self) -> None:
        for model in sde.MODELS.values():
            self.assertGreaterEqual(len(model.mutations), len(sde.MUTATION_KINDS))
            self.assertEqual({mutation.kind for mutation in model.mutations}, set(sde.MUTATION_KINDS))
        with self.assertRaises(sde.ValidationError):
            sde._validate_model(replace(sde.MODELS["counter"], initial_states=()))
        with self.assertRaises(sde.ValidationError):
            sde._validate_model(replace(sde.MODELS["counter"], variables=(sde.Variable("count", 2, 0),)))

    def test_import_is_independent_of_production_verification(self) -> None:
        source = inspect.getsource(sde)
        for forbidden in ("import z3", "from z3", "import tlc", "from tlc",
                          "koa_verify", "z3_runner", "smt_emit", "hir_to_smt",
                          "subprocess", "compiler.verify"):
            self.assertNotIn(forbidden, source)
        result = subprocess.run(
            [sys.executable, "-B", str(CLI), "check"],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("3/3 match", result.stdout)

    def test_cli_emit_check_freeze_and_kill_report(self) -> None:
        emit = subprocess.run(
            [sys.executable, "-B", str(CLI), "emit", "counter"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        self.assertEqual(emit.stdout, (BASELINES / "counter.json").read_text(encoding="utf-8"))

        report = subprocess.run(
            [sys.executable, "-B", str(CLI), "kill-report", "capacity_1_pool"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(report.returncode, 0, report.stderr)
        kills = json.loads(report.stdout)
        self.assertEqual(len(kills), 3)
        self.assertTrue(all(item["killed"] for item in kills))

        bad = subprocess.run(
            [sys.executable, "-B", str(CLI), "check", "--baseline-dir", str(ROOT / "tests" / "fixtures" / "missing")],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("missing", bad.stderr)

        with tempfile.TemporaryDirectory() as directory:
            frozen = Path(directory)
            freeze = subprocess.run(
                [sys.executable, "-B", str(CLI), "freeze", "--baseline-dir", str(frozen)],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(freeze.returncode, 0, freeze.stderr)
            for name in sde.MODEL_NAMES:
                self.assertEqual(
                    (frozen / f"{name}.json").read_bytes(),
                    (BASELINES / f"{name}.json").read_bytes(),
                )

    def test_no_conflict_markers_in_added_files(self) -> None:
        added = [
            ROOT / "tools" / "fv_verify" / "small_domain_enum.py",
            ROOT / "tests" / "test_kov1923_small_domain_enum.py",
            ROOT / "docs" / "bmc-small-domain-enum.md",
        ]
        added.extend(BASELINES.glob("*.json"))
        start_marker = "<" * 7
        end_marker = ">" * 7
        for path in added:
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(start_marker, text, path)
                self.assertNotIn(end_marker, text, path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
