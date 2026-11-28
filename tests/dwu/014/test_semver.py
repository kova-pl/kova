"""SemVer and dependency requirement vectors for DWU 014."""

from __future__ import annotations

import unittest

import support  # noqa: F401
from tools.registry.index_format import (
    SemVer,
    VersionRequirement,
    version_sort_key,
)
from tools.registry.index_format.errors import IndexFormatError


class SemVerTests(unittest.TestCase):
    def test_strict_versions_round_trip(self) -> None:
        values = {
            "0.0.0": "0.0.0",
            "1.2.3": "1.2.3",
            "1.0.0-alpha": "1.0.0-alpha",
            "1.0.0-alpha.1": "1.0.0-alpha.1",
            "1.0.0-rc.1+build.7": "1.0.0-rc.1+build.7",
            "1.0.0+001": "1.0.0+001",
            "4294967295.0.0": "4294967295.0.0",
        }
        for raw, expected in values.items():
            with self.subTest(raw=raw):
                self.assertEqual(str(SemVer.parse(raw)), expected)

    def test_invalid_versions_fail_closed(self) -> None:
        for raw in (
            "",
            "1",
            "1.2",
            "1.2.3.4",
            "01.2.3",
            "1.02.3",
            "1.2.03",
            "1.2.3-01",
            "1.2.3-alpha..1",
            "1.2.3+",
            "v1.2.3",
            "1.2.3_rc",
            "1.2.3-ä",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(IndexFormatError) as raised:
                    SemVer.parse(raw)
                self.assertEqual(raised.exception.code, "invalid_semver")

    def test_precedence_matches_semver_spec(self) -> None:
        values = [
            "1.0.0",
            "1.0.0-rc.1",
            "1.0.0-beta.11",
            "1.0.0-beta.2",
            "1.0.0-beta",
            "1.0.0-alpha.beta",
            "1.0.0-alpha.1",
            "1.0.0-alpha",
        ]
        self.assertEqual(
            sorted(values, key=version_sort_key),
            list(reversed(values)),
        )

    def test_build_metadata_is_a_deterministic_tie_break(self) -> None:
        first = SemVer.parse("1.0.0+build.1")
        second = SemVer.parse("1.0.0+build.2")
        self.assertEqual(first.precedence_key, second.precedence_key)
        self.assertLess(first.sort_key, second.sort_key)

    def test_requirements_are_normalized(self) -> None:
        values = {
            "^ 1.2.3": "^1.2.3",
            ">= 1.2.0, < 2.0.0": ">=1.2.0,<2.0.0",
            "==1.2.3": "=1.2.3",
            "1.2": "1.2",
            "1.*": "1.*",
            "^1.2 || >=2.1, <3.0": "^1.2 || >=2.1,<3.0",
        }
        for raw, expected in values.items():
            with self.subTest(raw=raw):
                self.assertEqual(str(VersionRequirement.parse(raw)), expected)

    def test_invalid_requirements_are_rejected(self) -> None:
        for raw in (
            "",
            ">=",
            "1.2.3 ||",
            "1.2.3, 2.0.0,",
            "^1.*",
            "1.2.3-alpha.01",
            "1.2.3 2.0.0",
            "1.2.3 || 1.2.3",
            "1.2.3, 1.2.3",
            "not a range",
            "*+build.1",
            "*-alpha",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(IndexFormatError) as raised:
                    VersionRequirement.parse(raw)
                self.assertEqual(
                    raised.exception.code,
                    "invalid_version_requirement",
                )

    def test_normalized_requirement_respects_the_length_limit(self) -> None:
        raw = "||".join(str(major) for major in range(1, 201))
        self.assertEqual(len(raw), 890)
        with self.assertRaises(IndexFormatError) as raised:
            VersionRequirement.parse(raw)
        self.assertEqual(
            raised.exception.code,
            "invalid_version_requirement",
        )


if __name__ == "__main__":
    unittest.main()
