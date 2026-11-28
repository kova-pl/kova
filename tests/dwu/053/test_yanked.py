"""Yanked-version policy tests for DWU 053."""

from __future__ import annotations

import unittest

import support
from tools.registry.solver import (
    MissingPackageError,
    UnsatisfiableError,
    solve,
)


class YankedVersionTests(unittest.TestCase):
    def test_highest_non_yanked_version_wins(self) -> None:
        resolution = solve(support.yanked_snapshot(), {"tool": "*"})
        self.assertEqual(resolution["tool"], "1.5.0")
        self.assertFalse(resolution.selection("tool").yanked)

    def test_exact_requirement_does_not_override_yank(self) -> None:
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(support.yanked_snapshot(), {"tool": "=2.0.0"})
        self.assertEqual(raised.exception.code, "yanked_only")
        self.assertIn("yanked or not explicitly allowed", str(raised.exception))
        self.assertIn("security regression", str(raised.exception))

    def test_pin_allows_a_yanked_version(self) -> None:
        resolution = solve(
            support.yanked_snapshot(),
            {"tool": "*"},
            pinned={"tool": "2.0.0"},
        )
        self.assertEqual(resolution["tool"], "2.0.0")
        self.assertTrue(resolution.selection("tool").yanked)

    def test_lock_allows_a_yanked_version(self) -> None:
        resolution = solve(
            support.yanked_snapshot(),
            {"tool": "*"},
            locked={"tool": "1.0.0"},
        )
        self.assertEqual(resolution["tool"], "1.0.0")
        self.assertTrue(resolution.selection("tool").yanked)

    def test_exact_and_name_and_global_allow_forms(self) -> None:
        exact = solve(
            support.yanked_snapshot(),
            {"tool": "=2.0.0"},
            allow_yanked={"tool": "2.0.0"},
        )
        self.assertEqual(exact["tool"], "2.0.0")

        by_name = solve(
            support.yanked_snapshot(),
            {"tool": "=2.0.0"},
            allow_yanked={"tool"},
        )
        self.assertEqual(by_name["tool"], "2.0.0")

        global_allow = solve(
            support.yanked_snapshot(),
            {"tool": "=2.0.0"},
            allow_yanked=True,
        )
        self.assertEqual(global_allow["tool"], "2.0.0")

        stable_preferred = solve(
            support.yanked_snapshot(),
            {"tool": "*"},
            allow_yanked=True,
        )
        self.assertEqual(stable_preferred["tool"], "1.5.0")

    def test_two_item_tuple_is_an_allowance_collection(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "alpha",
                "1.0.0",
                yanked=True,
                yanked_reason="superseded",
            ),
            support.package(
                "beta",
                "2.0.0",
                yanked=True,
                yanked_reason="superseded",
            ),
        )
        resolution = solve(
            snapshot,
            {"alpha": "=1.0.0", "beta": "=2.0.0"},
            allow_yanked=("alpha", "beta"),
        )
        self.assertEqual(
            resolution.to_mapping(),
            {"alpha": "1.0.0", "beta": "2.0.0"},
        )

    def test_yanked_lock_falls_back_when_incompatible(self) -> None:
        resolution = solve(
            support.yanked_snapshot(),
            {"tool": ">=1.5"},
            locked={"tool": "1.0.0"},
        )
        self.assertEqual(resolution["tool"], "1.5.0")

    def test_allowed_yanked_version_can_rescue_a_stable_candidate(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "tool",
                "1.5.0",
                normal=(support.dependency("missing", "*"),),
            ),
            support.package(
                "tool",
                "2.0.0",
                yanked=True,
                yanked_reason="only remaining compatible release",
            ),
        )
        resolution = solve(
            snapshot,
            {"tool": "*"},
            allow_yanked={"tool"},
        )
        self.assertEqual(resolution["tool"], "2.0.0")
        self.assertTrue(resolution.selection("tool").yanked)

    def test_unpublished_pin_is_reported_as_missing(self) -> None:
        with self.assertRaises(MissingPackageError) as raised:
            solve(
                support.yanked_snapshot(),
                {"tool": "*"},
                pinned={"tool": "9.9.9"},
            )
        self.assertEqual(raised.exception.code, "missing_package")
        self.assertIn("pinned version 9.9.9", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
