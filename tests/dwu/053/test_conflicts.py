"""Unsatisfiable, missing-package, cycle, and malformed-input tests."""

from __future__ import annotations

import unittest

import support
from tools.registry.index_format import Dependencies, Dependency, PackageRecord
from tools.registry.solver import (
    DependencyCycleError,
    InvalidRequestError,
    InvalidSnapshotError,
    MissingPackageError,
    SolverLimitError,
    UnsatisfiableError,
    solve,
)


class ConflictExplanationTests(unittest.TestCase):
    def test_unsatisfiable_diamond_has_derivation_chain(self) -> None:
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(support.unsatisfiable_snapshot(), {"app": "^1"})
        error = raised.exception
        text = error.render()
        self.assertIn("version solving failed", text)
        self.assertIn(
            "no published version of shared satisfies all requirements",
            text,
        )
        self.assertIn("alpha 1.0.0 requires shared >=1,<2", text)
        self.assertIn("beta 1.0.0 requires shared >=2", text)
        self.assertIn("published versions: 1.0.0, 2.0.0", text)

        kinds = {
            incompatibility.kind
            for incompatibility in error.explanation.incompatibilities
        }
        self.assertIn("solve_failure", kinds)
        self.assertIn("decision", kinds)
        self.assertIn("no_version", kinds)
        mapping = error.explanation.to_mapping()
        self.assertEqual(mapping["code"], "unsatisfiable")
        self.assertEqual(mapping["root"]["kind"], "solve_failure")

    def test_requirement_leaves_negate_allowed_target_versions(self) -> None:
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(
                support.unsatisfiable_snapshot(),
                {"app": "^1", "shared": "^1"},
                pinned={"shared": "1.0.0"},
            )
        leaves = {
            leaf.message: leaf.to_mapping()["terms"]
            for leaf in raised.exception.explanation.terminal_incompatibilities
        }
        cases = (
            ("alpha 1.0.0 requires shared >=1,<2", "alpha", "1.0.0", "1.0.0"),
            ("beta 1.0.0 requires shared >=2", "beta", "1.0.0", "2.0.0"),
            ("root requires shared ^1", "<root>", "<root>", "1.0.0"),
            ("pin requires shared =1.0.0", None, None, "1.0.0"),
        )
        for message, parent, parent_version, target_version in cases:
            with self.subTest(message=message):
                expected = []
                if parent is not None:
                    expected.append(
                        {
                            "package": parent,
                            "positive": True,
                            "versions": [parent_version],
                        }
                    )
                expected.append(
                    {
                        "package": "shared",
                        "positive": False,
                        "versions": [target_version],
                    }
                )
                self.assertEqual(leaves[message], expected)

    def test_missing_package_fails_closed_with_clear_chain(self) -> None:
        with self.assertRaises(MissingPackageError) as raised:
            solve(support.ecosystem_snapshot(), {"absent": "^1"})
        error = raised.exception
        self.assertEqual(error.code, "missing_package")
        self.assertIn(
            "package absent has no published versions",
            error.render(),
        )
        self.assertIn("root requires absent ^1", error.render())

    def test_cycle_is_rejected_with_explicit_chain(self) -> None:
        with self.assertRaises(DependencyCycleError) as raised:
            solve(support.cycle_snapshot(), {"loop_a": "*"})
        error = raised.exception
        self.assertEqual(error.code, "dependency_cycle")
        text = error.render()
        self.assertIn(
            "dependency cycle detected: "
            "loop_a 1.0.0 -> loop_b 1.0.0 -> loop_a 1.0.0",
            text,
        )
        self.assertIn("loop_a 1.0.0 requires loop_b *", text)
        self.assertIn("loop_b 1.0.0 requires loop_a *", text)

    def test_cycle_candidate_backtracks_to_acyclic_version(self) -> None:
        resolution = solve(
            support.cycle_backtracking_snapshot(),
            {"cycle_root": "*"},
        )
        self.assertEqual(
            resolution.to_mapping(),
            {
                "cycle_a": "1.0.0",
                "cycle_root": "1.0.0",
            },
        )

    def test_cycle_retries_count_against_search_budget(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "a",
                "1.0.0",
                normal=(support.dependency("b", "*"),),
            ),
            *(
                support.package(
                    "b",
                    version,
                    normal=(support.dependency("a", "*"),),
                )
                for version in ("1.0.0", "2.0.0", "3.0.0")
            ),
        )
        with self.assertRaises(SolverLimitError) as raised:
            solve(snapshot, {"a": "*"}, max_steps=2)
        self.assertEqual(raised.exception.code, "solver_limit")

        with self.assertRaises(DependencyCycleError):
            solve(snapshot, {"a": "*"}, max_steps=4)

    def test_cycle_constraint_conflict_prefers_version_explanation(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "a",
                "1.0.0",
                normal=(support.dependency("b", "*"),),
            ),
            support.package(
                "b",
                "1.0.0",
                normal=(support.dependency("a", "=2.0.0"),),
            ),
            support.package("a", "2.0.0"),
        )
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(snapshot, {"a": "=1.0.0"})
        self.assertEqual(raised.exception.code, "unsatisfiable")
        self.assertNotIsInstance(raised.exception, DependencyCycleError)
        self.assertIn(
            "selected a 1.0.0 no longer satisfies all requirements",
            str(raised.exception),
        )

    def test_malformed_requirement_is_an_input_error(self) -> None:
        with self.assertRaises(InvalidRequestError) as raised:
            solve(
                support.ecosystem_snapshot(),
                {"app": "not a range"},
            )
        self.assertEqual(
            raised.exception.code,
            "invalid_version_requirement",
        )

    def test_mixed_type_requirement_keys_are_input_errors(self) -> None:
        snapshot = support.ecosystem_snapshot()
        malformed = {"requirement": "^1", 1: "*", "unknown": True}
        cases = (
            ({"app": "^1", 1: "*"}, "requirements"),
            ({"app": malformed}, "requirements.app"),
            ([{"name": "app", **malformed}], "requirements.app"),
        )
        for requirements, path in cases:
            with self.subTest(requirements=requirements):
                with self.assertRaises(InvalidRequestError) as raised:
                    solve(snapshot, requirements)
                self.assertEqual(raised.exception.code, "invalid_request")
                self.assertEqual(raised.exception.path, path)

    def test_malformed_or_conflicting_options_fail_closed(self) -> None:
        snapshot = support.ecosystem_snapshot()
        cases = (
            {
                "pinned": [
                    ("left", "1.0.0"),
                    ("left", "2.0.0"),
                ],
            },
            {"requested_features": 42},
            {"allow_cycles": "yes"},
            {"include_dev": 1},
        )
        for options in cases:
            with self.subTest(options=options):
                with self.assertRaises(InvalidRequestError):
                    solve(snapshot, {"app": "^1"}, **options)

    def test_malformed_snapshot_is_rejected_before_search(self) -> None:
        malformed = support.snapshot(
            PackageRecord(
                name="broken",
                version="1.0.0",
                source=support.source("broken", "1.0.0"),
                dependencies=Dependencies(
                    normal=(
                        Dependency("other", "not a range"),
                    ),
                ),
            )
        )
        with self.assertRaises(InvalidSnapshotError) as raised:
            solve(malformed, {"broken": "*"})
        self.assertEqual(
            raised.exception.code,
            "invalid_version_requirement",
        )

    def test_explanation_rendering_has_stable_trailing_newline(self) -> None:
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(support.unsatisfiable_snapshot(), {"app": "^1"})
        explanation = raised.exception.explanation
        self.assertTrue(explanation.render().endswith("\n"))
        self.assertFalse(str(explanation).endswith("\n"))
        self.assertEqual(
            explanation.lines,
            tuple(explanation.render().splitlines()),
        )

    def test_deep_conflict_tree_renders_without_recursion_limit(self) -> None:
        length = 550
        packages = []
        for index in range(length):
            name = f"deep{index:04d}"
            dependencies = (
                support.dependency(f"deep{index + 1:04d}", "*"),
            )
            if index + 1 == length:
                dependencies = (support.dependency("missing", "*"),)
            packages.append(support.package(name, "1.0.0", normal=dependencies))

        with self.assertRaises(UnsatisfiableError) as raised:
            solve(support.snapshot(*packages), {"deep0000": "*"})
        explanation = raised.exception.explanation
        text = explanation.render()
        self.assertIn("package missing has no published versions", text)
        self.assertGreater(len(explanation.incompatibilities), length)
        self.assertEqual(explanation.to_mapping()["code"], "missing_package")


if __name__ == "__main__":
    unittest.main()
