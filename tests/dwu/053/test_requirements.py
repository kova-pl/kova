"""SemVer requirement matching vectors for DWU 053."""

from __future__ import annotations

import unittest

import support  # noqa: F401
from tools.registry.solver import (
    InvalidRequestError,
    parse_requirement,
    requirement_matches,
)


class RequirementMatchingTests(unittest.TestCase):
    def test_exact_and_build_metadata(self) -> None:
        self.assertTrue(requirement_matches("1.2.3", "1.2.3"))
        self.assertTrue(requirement_matches("1.2.3", "1.2.3+build.7"))
        self.assertTrue(requirement_matches("=1.2.3", "1.2.3+other"))
        self.assertTrue(
            requirement_matches(
                "=1.2.3+build.7",
                "1.2.3+build.7",
            )
        )
        self.assertFalse(
            requirement_matches(
                "=1.2.3+build.7",
                "1.2.3+build.8",
            )
        )
        self.assertFalse(requirement_matches("1.2.3", "1.2.4"))

    def test_explicit_build_applies_to_every_comparator(self) -> None:
        vectors = (
            (">=1.2.3+linux", "1.2.4+linux", True),
            (">=1.2.3+linux", "1.2.4+windows", False),
            ("^1.2.3+linux", "1.3.0+linux", True),
            ("^1.2.3+linux", "1.3.0+windows", False),
            ("~1.2.3+linux", "1.2.9+windows", False),
            ("<2.0.0+linux", "1.9.9+windows", False),
            ("<=1.2.3+linux", "1.2.3+linux", True),
        )
        for requirement, version, expected in vectors:
            with self.subTest(requirement=requirement, version=version):
                self.assertEqual(
                    requirement_matches(requirement, version),
                    expected,
                )

    def test_partial_and_wildcard_ranges(self) -> None:
        vectors = (
            ("1", "1.9.9", True),
            ("1", "2.0.0", False),
            ("1.2", "1.2.9", True),
            ("1.2", "1.3.0", False),
            ("1.*", "1.99.0", True),
            ("1.*", "1.0.0-rc.1", True),
            ("1.*", "2.0.0-rc.1", False),
            ("1.*", "2.0.0", False),
            ("1.2.*", "1.2.99", True),
            ("1.2.*", "1.2.0-rc.1", True),
            ("1.2.*", "1.3.0-rc.1", False),
            ("1.2.*", "1.3.0", False),
            ("=1.2", "1.2.4", True),
            ("=1.2", "1.3.0", False),
        )
        for requirement, version, expected in vectors:
            with self.subTest(requirement=requirement, version=version):
                self.assertEqual(
                    requirement_matches(requirement, version),
                    expected,
                )

    def test_caret_ranges(self) -> None:
        vectors = (
            ("^1.2.3", "1.2.2", False),
            ("^1.2.3", "1.2.3", True),
            ("^1.2.3", "1.9.9", True),
            ("^1.2.3", "2.0.0", False),
            ("^0.2.3", "0.2.9", True),
            ("^0.2.3", "0.3.0", False),
            ("^0.0.3", "0.0.3", True),
            ("^0.0.3", "0.0.4", False),
            ("^0.0", "0.0.9", True),
            ("^0.0", "0.1.0", False),
            ("^0", "0.9.0", True),
            ("^0", "1.0.0", False),
        )
        for requirement, version, expected in vectors:
            with self.subTest(requirement=requirement, version=version):
                self.assertEqual(
                    requirement_matches(requirement, version),
                    expected,
                )

    def test_tilde_ranges(self) -> None:
        vectors = (
            ("~1.2.3", "1.2.9", True),
            ("~1.2.3", "1.3.0", False),
            ("~1.2", "1.2.99", True),
            ("~1.2", "1.3.0", False),
            ("~1", "1.99.0", True),
            ("~1", "2.0.0", False),
        )
        for requirement, version, expected in vectors:
            with self.subTest(requirement=requirement, version=version):
                self.assertEqual(
                    requirement_matches(requirement, version),
                    expected,
                )

    def test_comparators_intersections_and_unions(self) -> None:
        vectors = (
            (">=1.2,<2", "1.5.0", True),
            (">=1.2,<2", "2.0.0", False),
            (">1.2", "1.3.0", True),
            (">1.2", "1.2.99", False),
            ("<=1.2", "1.2.99", True),
            ("<=1.2", "1.3.0", False),
            ("<1.2", "1.1.99", True),
            ("<1.2", "1.2.0", False),
            ("^1 || >=3", "1.8.0", True),
            ("^1 || >=3", "2.5.0", False),
            ("^1 || >=3", "3.0.0", True),
            ("*", "999.0.0", True),
        )
        for requirement, version, expected in vectors:
            with self.subTest(requirement=requirement, version=version):
                self.assertEqual(
                    requirement_matches(requirement, version),
                    expected,
                )

    def test_prerelease_precedence_is_semver_order(self) -> None:
        self.assertTrue(
            requirement_matches(">=1.0.0-alpha", "1.0.0-alpha.1")
        )
        self.assertTrue(requirement_matches(">=1.0.0-alpha", "1.0.0"))
        self.assertFalse(requirement_matches("<1.0.0", "1.0.0"))
        self.assertTrue(requirement_matches("<1.0.0", "1.0.0-rc.1"))
        self.assertFalse(
            requirement_matches("^1.2.3", "1.2.3-alpha.1")
        )

    def test_requirement_is_normalized(self) -> None:
        parsed = parse_requirement(">= 1.2.0, < 2.0.0 || ~3.1")
        self.assertEqual(parsed.text, ">=1.2.0,<2.0.0 || ~3.1")
        self.assertTrue(parsed.matches("1.5.0"))
        self.assertTrue(parsed.matches("3.1.9"))
        self.assertFalse(parsed.matches("3.2.0"))

    def test_malformed_requirement_fails_closed(self) -> None:
        for requirement in (
            "",
            ">=",
            "1.2.3 ||",
            "^1.*",
            "1.2.3-alpha.01",
            "1.2.3, 2.0.0,",
            "not a range",
        ):
            with self.subTest(requirement=requirement):
                with self.assertRaises(InvalidRequestError) as raised:
                    parse_requirement(requirement)
                self.assertEqual(
                    raised.exception.code,
                    "invalid_version_requirement",
                )


if __name__ == "__main__":
    unittest.main()
