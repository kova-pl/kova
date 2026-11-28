"""Integration with canonical index-format JSON and NDJSON snapshots."""

from __future__ import annotations

import unittest

import support
from tools.registry.index_format import (
    parse_auto,
    parse_ndjson,
    parse_snapshot,
    serialize_ndjson,
    serialize_snapshot,
)
from tools.registry.solver import solve


class IndexFormatIntegrationTests(unittest.TestCase):
    def test_canonical_json_round_trip_resolves_identically(self) -> None:
        original = support.ecosystem_snapshot()
        encoded = serialize_snapshot(original)
        parsed = parse_snapshot(encoded)
        self.assertEqual(parsed.digest, original.digest)
        self.assertEqual(
            solve(original, {"app": "^1"}).render(),
            solve(parsed, {"app": "^1"}).render(),
        )

    def test_ndjson_round_trip_resolves_identically(self) -> None:
        original = support.ecosystem_snapshot()
        encoded = serialize_ndjson(original)
        parsed = parse_ndjson(encoded)
        auto = parse_auto(encoded)
        expected = solve(original, {"app": "^1"}).to_mapping()
        self.assertEqual(solve(parsed, {"app": "^1"}).to_mapping(), expected)
        self.assertEqual(solve(auto, {"app": "^1"}).to_mapping(), expected)

    def test_yanked_metadata_survives_index_round_trip(self) -> None:
        original = support.yanked_snapshot()
        parsed = parse_snapshot(serialize_snapshot(original))
        resolution = solve(parsed, {"tool": "*"})
        self.assertEqual(resolution["tool"], "1.5.0")

    def test_canonical_snapshot_may_arrive_unsorted(self) -> None:
        original = support.ecosystem_snapshot()
        reordered = support.Snapshot(
            epoch=original.epoch,
            packages=tuple(reversed(original.packages)),
        )
        self.assertEqual(
            solve(original, {"app": "^1"}).to_mapping(),
            solve(reordered, {"app": "^1"}).to_mapping(),
        )


if __name__ == "__main__":
    unittest.main()
