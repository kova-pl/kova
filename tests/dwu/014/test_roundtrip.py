"""Golden snapshot, canonicalization, and digest tests for DWU 014."""

from __future__ import annotations

import hashlib
import json
import random
import unittest

import support
from tools.registry.index_format import (
    FORMAT,
    PackageRecord,
    Snapshot,
    canonical_json_bytes,
    canonicalize,
    parse_auto,
    parse_ndjson,
    parse_snapshot,
    serialize_ndjson,
    serialize_snapshot,
    snapshot_digest,
)


def shuffled_value(value: object, rng: random.Random) -> object:
    if isinstance(value, dict):
        items = list(value.items())
        rng.shuffle(items)
        return {key: shuffled_value(item, rng) for key, item in items}
    if isinstance(value, list):
        items = [shuffled_value(item, rng) for item in value]
        rng.shuffle(items)
        return items
    return value


class GoldenSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.golden_json = support.GOLDEN_JSON.read_bytes()
        cls.golden_ndjson = support.GOLDEN_NDJSON.read_bytes()
        cls.snapshot = parse_snapshot(cls.golden_json)
        cls.mapping = json.loads(cls.golden_json)

    def test_golden_json_is_exact(self) -> None:
        self.assertEqual(serialize_snapshot(self.snapshot).encode(), self.golden_json)

    def test_golden_ndjson_is_exact(self) -> None:
        self.assertEqual(serialize_ndjson(self.snapshot).encode(), self.golden_ndjson)

    def test_both_encodings_parse_to_the_same_snapshot(self) -> None:
        from_json = parse_snapshot(self.golden_json)
        from_ndjson = parse_ndjson(self.golden_ndjson)
        from_auto = parse_auto(self.golden_ndjson)
        self.assertEqual(from_json, from_ndjson)
        self.assertEqual(from_json, from_auto)
        self.assertEqual(from_json.digest, support.GOLDEN_DIGEST)
        self.assertEqual(snapshot_digest(from_json), support.GOLDEN_DIGEST)

    def test_golden_metadata_and_sorted_versions(self) -> None:
        snapshot = parse_snapshot(self.golden_json)
        self.assertEqual(snapshot.format, FORMAT)
        self.assertEqual(snapshot.epoch, 42)
        self.assertEqual(
            [record.version for record in snapshot.packages],
            ["1.4.3", "1.2.0", "2.0.0-rc.1", "2.0.0", "0.9.0"],
        )
        self.assertEqual(
            [record.name for record in snapshot.packages],
            ["http_client", "json_core", "json_core", "json_core", "legacy_net"],
        )

    def test_digest_preimage_excludes_digest_member(self) -> None:
        body = {key: value for key, value in self.mapping.items() if key != "digest"}
        actual = "sha256:" + hashlib.sha256(canonical_json_bytes(body)).hexdigest()
        self.assertEqual(self.mapping["digest"], actual)

    def test_shuffled_input_is_canonicalized(self) -> None:
        shuffled = shuffled_value(self.mapping, random.Random(14))
        shuffled_text = json.dumps(
            shuffled,
            ensure_ascii=False,
            indent=2,
            sort_keys=False,
        )
        snapshot = parse_snapshot(shuffled_text)
        self.assertEqual(snapshot.digest, support.GOLDEN_DIGEST)
        self.assertEqual(
            serialize_snapshot(snapshot).encode(),
            self.golden_json,
        )
        self.assertEqual(
            canonicalize(shuffled_text, ndjson=True).encode(),
            self.golden_ndjson,
        )

    def test_serializer_sorts_programmatic_values(self) -> None:
        first = parse_snapshot(self.golden_json)
        reversed_packages = tuple(reversed(first.packages))
        reordered = Snapshot(epoch=first.epoch, packages=reversed_packages)
        self.assertEqual(serialize_snapshot(reordered).encode(), self.golden_json)

    def test_tampering_is_detected(self) -> None:
        tampered = json.loads(self.golden_json)
        tampered["packages"][0]["version"] = "1.4.4"
        with self.assertRaises(Exception) as raised:
            parse_snapshot(json.dumps(tampered))
        self.assertEqual(raised.exception.code, "digest_mismatch")

    def test_empty_snapshot_round_trips(self) -> None:
        empty = Snapshot(epoch=0, packages=())
        for encoded, parser in (
            (serialize_snapshot(empty), parse_snapshot),
            (serialize_ndjson(empty), parse_ndjson),
        ):
            with self.subTest(parser=parser.__name__):
                self.assertEqual(parser(encoded), empty)

    def test_ndjson_accepts_crlf_record_separators(self) -> None:
        payload = self.golden_ndjson.replace(b"\n", b"\r\n")
        self.assertEqual(parse_ndjson(payload), self.snapshot)
        self.assertEqual(parse_auto(payload), self.snapshot)

    def test_ndjson_round_trips_unicode_line_separators_in_yank_reason(self) -> None:
        reason = "superseded\u2028by net_core 2.0"
        snapshot = support.snapshot(
            support.package(yanked=True, yanked_reason=reason)
        )
        encoded = serialize_ndjson(snapshot)
        self.assertIn(reason, encoded)
        self.assertEqual(parse_ndjson(encoded), snapshot)

    def test_package_records_are_immutable_values(self) -> None:
        record = self.snapshot.packages[0]
        self.assertIsInstance(record, PackageRecord)
        with self.assertRaises((AttributeError, TypeError)):
            record.version = "9.9.9"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
