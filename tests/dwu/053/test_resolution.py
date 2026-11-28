"""Successful resolution behavior for DWU 053."""

from __future__ import annotations

import unittest

import support
from tools.registry.index_format import VersionRequirement
from tools.registry.solver import (
    PackageRequest,
    Resolution,
    solve,
)


class ResolutionTests(unittest.TestCase):
    def test_diamond_and_backtracking_choose_highest_consistent(self) -> None:
        resolution = solve(support.ecosystem_snapshot(), {"app": "^1"})
        self.assertEqual(
            resolution.to_mapping(),
            {
                "app": "1.0.0",
                "left": "1.0.0",
                "right": "1.0.0",
                "shared": "1.5.0",
            },
        )
        self.assertIsInstance(resolution, Resolution)
        self.assertEqual(resolution["left"], "1.0.0")
        self.assertEqual(dict(resolution), resolution.versions)
        self.assertEqual(len(resolution), 4)
        self.assertIn("shared", resolution)

    def test_highest_compatible_versions_are_preferred(self) -> None:
        resolution = solve(
            support.ecosystem_snapshot(),
            {"shared": "^1"},
        )
        self.assertEqual(resolution.to_mapping(), {"shared": "1.5.0"})

    def test_pinned_version_is_a_hard_constraint(self) -> None:
        resolution = solve(
            support.ecosystem_snapshot(),
            {"left": "^1"},
            pinned={"left": "1.0.0"},
        )
        self.assertEqual(resolution["left"], "1.0.0")

        with self.assertRaises(Exception) as raised:
            solve(
                support.ecosystem_snapshot(),
                {"left": "^2"},
                pinned={"left": "1.0.0"},
            )
        self.assertEqual(raised.exception.code, "unsatisfiable")

    def test_locked_version_is_preferred_over_higher_versions(self) -> None:
        resolution = solve(
            support.ecosystem_snapshot(),
            {"shared": "^1"},
            locked={"shared": "1.0.0"},
        )
        self.assertEqual(resolution["shared"], "1.0.0")

    def test_feature_requests_are_unioned(self) -> None:
        resolution = solve(
            support.feature_snapshot(),
            {"feature_app": "*"},
        )
        self.assertEqual(resolution.features["feature_lib"], ("cli", "tls"))
        self.assertEqual(
            resolution.selection("feature_lib").render(),
            "feature_lib 1.0.0 features=cli,tls",
        )

    def test_root_feature_requests_are_recorded(self) -> None:
        resolution = solve(
            support.feature_snapshot(),
            {"feature_lib": "*"},
            requested_features={"feature_lib": ("z", "a")},
        )
        self.assertEqual(resolution.features["feature_lib"], ("a", "z"))

    def test_root_input_forms(self) -> None:
        snapshot = support.ecosystem_snapshot()
        first = solve(snapshot, {"app": "^1"})
        second = solve(
            snapshot,
            [PackageRequest("app", "^1")],
        )
        third = solve(snapshot, "app@^1")
        fourth = solve(
            snapshot,
            [("app", {"requirement": "^1", "features": ()})],
        )
        fifth = solve(
            snapshot,
            {"app": VersionRequirement.parse("^1")},
        )
        sixth = solve(snapshot, "app>=1")
        self.assertEqual(first, second)
        self.assertEqual(first, third)
        self.assertEqual(first, fourth)
        self.assertEqual(first, fifth)
        self.assertEqual(first, sixth)

    def test_dev_and_build_groups_are_opt_in(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "grouped",
                "1.0.0",
                normal=(support.dependency("normal_dep", "*"),),
                dev=(support.dependency("dev_dep", "*"),),
                build=(support.dependency("build_dep", "*"),),
            ),
            support.package("normal_dep", "1.0.0"),
            support.package("dev_dep", "1.0.0"),
            support.package("build_dep", "1.0.0"),
        )
        normal = solve(snapshot, {"grouped": "*"})
        self.assertEqual(
            set(normal),
            {"grouped", "normal_dep"},
        )
        all_groups = solve(
            snapshot,
            {"grouped": "*"},
            dependency_groups=("normal", "dev", "build"),
        )
        self.assertEqual(
            set(all_groups),
            {"grouped", "normal_dep", "dev_dep", "build_dep"},
        )

    def test_consistent_cycle_can_be_explicitly_allowed(self) -> None:
        resolution = solve(
            support.cycle_snapshot(),
            {"loop_a": "*"},
            allow_cycles=True,
        )
        self.assertEqual(
            resolution.to_mapping(),
            {"loop_a": "1.0.0", "loop_b": "1.0.0"},
        )

    def test_resolution_serialization_is_sorted_and_canonical(self) -> None:
        resolution = solve(support.ecosystem_snapshot(), {"app": "^1"})
        self.assertEqual(
            resolution.render(),
            "\n".join(
                (
                    "app 1.0.0",
                    "left 1.0.0",
                    "right 1.0.0",
                    "shared 1.5.0",
                )
            ),
        )
        self.assertEqual(
            resolution.to_json(),
            '{"selections":['
            '{"features":[],"name":"app","version":"1.0.0","yanked":false},'
            '{"features":[],"name":"left","version":"1.0.0","yanked":false},'
            '{"features":[],"name":"right","version":"1.0.0","yanked":false},'
            '{"features":[],"name":"shared","version":"1.5.0","yanked":false}'
            "]}",
        )


if __name__ == "__main__":
    unittest.main()
