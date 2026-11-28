"""Acceptance tests for the Kovar v1 debug layout descriptors."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.debug.layout_contract.validate import (
    ValidationError,
    loads_descriptor,
    make_descriptor,
    validate_descriptor,
)


GOLDEN = Path(__file__).with_name("golden")
VALIDATOR = (
    Path(__file__).resolve().parents[3] / "tools/debug/layout_contract/validate.py"
)
TARGETS = {
    "arm64-darwin": ("arm64-apple-darwin", 64, "kovar.runtime.v1.le64"),
    "x86_64-linux": ("x86_64-unknown-linux-gnu", 64, "kovar.runtime.v1.le64"),
    "x86_64-windows": ("x86_64-pc-windows-msvc", 64, "kovar.runtime.v1.le64"),
    "wasm32": ("wasm32-unknown-unknown", 32, "kovar.runtime.v1.le32"),
}


class LayoutContractTests(unittest.TestCase):
    def setUp(self):
        self.sample = GOLDEN / "wasm32.json"
        self.descriptor = json.loads(self.sample.read_text(encoding="utf-8"))

    def test_round_trip_for_all_golden_targets(self):
        self.assertEqual({path.stem for path in GOLDEN.glob("*.json")}, TARGETS.keys())
        for name, (triple, pointer_width, layout_id) in TARGETS.items():
            with self.subTest(target=name):
                build_id = f"dwu-015-{name}"
                golden = loads_descriptor(
                    (GOLDEN / f"{name}.json").read_text(encoding="utf-8"), build_id=build_id,
                )
                self.assertEqual(golden["schema"], "kovar.debug.layout.v1")
                self.assertEqual(golden["layout_id"], layout_id)
                self.assertEqual(golden["target"], {
                    "triple": triple, "pointer_width": pointer_width, "endianness": "little",
                })
                self.assertEqual(golden, make_descriptor(build_id, triple))
                self.assertEqual(golden, loads_descriptor(json.dumps(golden, sort_keys=True)))

    def test_unsupported_schema_version(self):
        self.descriptor["schema"] = "kovar.debug.layout.v2"
        with self.assertRaisesRegex(ValidationError, "unsupported schema"):
            validate_descriptor(self.descriptor)

    def test_unknown_and_incompatible_layout_ids(self):
        for layout_id in ("kovar.runtime.v99.le32", "kovar.runtime.v1.le64", None):
            with self.subTest(layout_id=layout_id):
                self.descriptor["layout_id"] = layout_id
                with self.assertRaisesRegex(ValidationError, "unsupported layout ID"):
                    validate_descriptor(self.descriptor)

    def test_mismatched_target_properties(self):
        for field, value in (
            ("triple", "unknown-unknown-unknown"),
            ("pointer_width", 64),
            ("endianness", "big"),
        ):
            with self.subTest(field=field):
                target = self.descriptor["target"]
                original = target[field]
                target[field] = value
                with self.assertRaisesRegex(ValidationError, f"target\\.{field}"):
                    validate_descriptor(self.descriptor)
                target[field] = original

    def test_invalid_and_mismatched_build_ids(self):
        with self.assertRaisesRegex(ValidationError, "does not match the artifact"):
            validate_descriptor(self.descriptor, build_id="other-build")
        self.descriptor["build_id"] = ""
        with self.assertRaisesRegex(ValidationError, "expected a nonempty build identifier"):
            validate_descriptor(self.descriptor)

    def test_overlapping_common_fields(self):
        self.descriptor["types"]["SlotMap"]["fields"]["state"]["offset"] = 31
        with self.assertRaisesRegex(ValidationError, "overlapping fields.*free.*state"):
            validate_descriptor(self.descriptor)

    def test_overlapping_variant_and_common_fields(self):
        self.descriptor["types"]["String"]["variants"]["inline"]["inline_data"]["offset"] = 1
        with self.assertRaisesRegex(ValidationError, "overlapping fields.*inline_data.*meta"):
            validate_descriptor(self.descriptor)

    def test_out_of_bounds_field_offsets_and_sizes(self):
        field = self.descriptor["types"]["TypedBuffer"]["fields"]["data"]
        for offset, size in ((-1, 8), (48, 8), (44, 8), (0, 0), (0, 49)):
            with self.subTest(offset=offset, size=size):
                field.update(offset=offset, size=size)
                with self.assertRaisesRegex(ValidationError, "data: field is out of bounds"):
                    validate_descriptor(self.descriptor)

    def test_non_integer_field_offsets(self):
        field = self.descriptor["types"]["String"]["fields"]["meta"]
        for offset in (True, 23.0, "23", None):
            with self.subTest(offset=offset):
                field["offset"] = offset
                with self.assertRaisesRegex(ValidationError, "offset and size must be integers"):
                    validate_descriptor(self.descriptor)

    def test_in_bounds_fields_cannot_change_under_the_same_layout_id(self):
        fields = self.descriptor["types"]["Bytes"]["fields"]
        fields["handle"]["offset"], fields["inline_address"]["offset"] = 8, 0
        with self.assertRaisesRegex(ValidationError, r"handle\.offset: expected 0"):
            validate_descriptor(self.descriptor)

    def test_rejects_changed_discriminants(self):
        storage = self.descriptor["types"]["String"]["discriminants"]["storage"]
        storage["values"]["island"] = "0xc0"
        with self.assertRaisesRegex(ValidationError, "island: expected '0x80'"):
            validate_descriptor(self.descriptor)

    def test_missing_and_unexpected_types(self):
        types = self.descriptor["types"]
        vec = types.pop("Vec")
        with self.assertRaisesRegex(ValidationError, "Vec: missing property"):
            validate_descriptor(self.descriptor)
        types.update(Vec=vec, Unknown=vec)
        with self.assertRaisesRegex(ValidationError, "Unknown: unexpected property"):
            validate_descriptor(self.descriptor)

    def test_malformed_json(self):
        for source, message in (
            ("{", "invalid JSON"),
            ("[]", "expected an object"),
            ('{"nested":{"field":1,"field":2}}', "duplicate JSON property 'field'"),
            ('{"size":NaN}', "invalid JSON constant"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValidationError, message):
                    loads_descriptor(source)

    def test_cli_accepts_valid_file_and_reports_malformed_file(self):
        command = [sys.executable, "-B", str(VALIDATOR)]
        valid = subprocess.run(
            [*command, str(self.sample), "--build-id", self.descriptor["build_id"]],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(valid.stderr, "")

        with tempfile.TemporaryDirectory() as directory:
            malformed = Path(directory) / "malformed.json"
            malformed.write_text("{", encoding="utf-8")
            invalid = subprocess.run(
                [*command, str(malformed)], capture_output=True, text=True, check=False,
            )
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("malformed.json:", invalid.stderr)
        self.assertIn("invalid JSON", invalid.stderr)
