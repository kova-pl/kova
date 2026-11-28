"""Malformed-input rejection fixtures for DWU 014."""

from __future__ import annotations

import json
import sys
import unittest

import support
from tools.registry.index_format import (
    IndexFormatError,
    JSONParseError,
    parse_auto,
    parse_ndjson,
    parse_snapshot,
)


class RejectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads(
            (support.MALFORMED_DIR / "cases.json").read_text(encoding="utf-8")
        )

    def test_every_declared_case_has_one_fixture(self) -> None:
        declared = {case["file"] for case in self.manifest["cases"]}
        present = {
            path.name
            for path in support.MALFORMED_DIR.iterdir()
            if path.name != "cases.json"
        }
        self.assertEqual(declared, present)

    def test_every_fixture_is_rejected_with_its_declared_code(self) -> None:
        for case in self.manifest["cases"]:
            path = support.MALFORMED_DIR / case["file"]
            payload = path.read_bytes()
            parser = parse_ndjson if path.suffix == ".ndjson" else parse_snapshot
            with self.subTest(file=case["file"]):
                with self.assertRaises(IndexFormatError) as raised:
                    parser(payload)
                self.assertEqual(raised.exception.code, case["code"])
                self.assertTrue(raised.exception.path)

    def test_auto_rejects_a_malformed_json_snapshot(self) -> None:
        payload = (support.MALFORMED_DIR / "bad-epoch.json").read_bytes()
        with self.assertRaises(IndexFormatError) as raised:
            parse_auto(payload)
        self.assertEqual(raised.exception.code, "invalid_epoch")

    def test_trailing_junk_is_rejected(self) -> None:
        payload = support.GOLDEN_JSON.read_bytes() + b"{}"
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(payload)
        self.assertEqual(raised.exception.code, "malformed_json")

    def test_unknown_top_level_members_are_rejected(self) -> None:
        document = json.loads(support.GOLDEN_JSON.read_bytes())
        document["signature"] = "detached"
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(json.dumps(document))
        self.assertEqual(raised.exception.code, "unknown_field")

    def test_excessive_nesting_is_reported_as_malformed_json(self) -> None:
        depth = sys.getrecursionlimit() + 100
        payload = "[" * depth + "0" + "]" * depth
        with self.assertRaises(JSONParseError) as raised:
            parse_auto(payload)
        self.assertEqual(raised.exception.code, "malformed_json")
        self.assertTrue(raised.exception.path)

    def test_digest_mismatch_is_not_treated_as_a_warning(self) -> None:
        document = json.loads(support.GOLDEN_JSON.read_bytes())
        document["epoch"] = 43
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(json.dumps(document))
        self.assertEqual(raised.exception.code, "digest_mismatch")

    def test_ndjson_blank_lines_are_rejected(self) -> None:
        lines = support.GOLDEN_NDJSON.read_text(encoding="utf-8").splitlines()
        payload = (lines[0] + "\n\n" + "\n".join(lines[1:]) + "\n").encode()
        with self.assertRaises(IndexFormatError) as raised:
            parse_ndjson(payload)
        self.assertEqual(raised.exception.code, "invalid_ndjson")

    def test_explicit_null_optional_metadata_is_rejected(self) -> None:
        document = json.loads(support.GOLDEN_JSON.read_bytes())
        document["packages"][0]["source"]["revision"] = None
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(json.dumps(document))
        self.assertEqual(raised.exception.code, "invalid_source")

        document = json.loads(support.GOLDEN_JSON.read_bytes())
        document["packages"][0]["yanked_reason"] = None
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(json.dumps(document))
        self.assertEqual(raised.exception.code, "invalid_yank_metadata")

    def test_non_collection_dependency_groups_are_rejected(self) -> None:
        document = json.loads(support.GOLDEN_JSON.read_bytes())
        document["packages"][0]["dependencies"]["normal"] = None
        with self.assertRaises(IndexFormatError) as raised:
            parse_snapshot(json.dumps(document))
        self.assertEqual(raised.exception.code, "invalid_type")


if __name__ == "__main__":
    unittest.main()
