"""Generate and validate Kovar debug layout descriptors."""

import argparse
import json
from pathlib import Path
import re


SCHEMA = "kovar.debug.layout.v1"
TARGETS = {
    "arm64-apple-darwin": (64, "kovar.runtime.v1.le64"),
    "x86_64-unknown-linux-gnu": (64, "kovar.runtime.v1.le64"),
    "x86_64-pc-windows-msvc": (64, "kovar.runtime.v1.le64"),
    "wasm32-unknown-unknown": (32, "kovar.runtime.v1.le32"),
}
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")


class ValidationError(ValueError):
    """A descriptor is malformed or incompatible with the supported ABI."""


def _field(offset, size, kind, **metadata):
    return {"offset": offset, "size": size, "kind": kind, **metadata}


def _record(size, alignment, fields, **metadata):
    return {"size": size, "alignment": alignment, "fields": fields, **metadata}


def _align(offset, alignment):
    return (offset + alignment - 1) // alignment * alignment


def _abi_record(pointer_size, members, **metadata):
    # The scalar members in these records are naturally aligned on all v1 targets.
    widths = {
        "i64": 8, "u64": 8, "u32": 4,
        "address": pointer_size, "address_word": 8, "usize": pointer_size,
    }
    fields = {}
    offset = 0
    alignment = 1
    for name, kind in members:
        width = widths[kind]
        offset = _align(offset, width)
        fields[name] = _field(offset, width, kind)
        offset += width
        alignment = max(alignment, width)
    return _record(_align(offset, alignment), alignment, fields, **metadata)


def _types(pointer_size):
    string_view = {
        "ptr": _field(0, pointer_size, "address"),
        "owner_island": _field(8, pointer_size, "address"),
        "len": _field(16, 4, "u32"),
    }
    return {
        "String": _record(
            24, 8, {"meta": _field(23, 1, "u8", masks={"inline_len": "0x3f"})},
            variants={
                "inline": {"inline_data": _field(0, 23, "bytes")},
                "static": string_view,
                "island": {name: field.copy() for name, field in string_view.items()},
            },
            discriminants={"storage": {
                "field": "meta", "mask": "0xc0",
                "values": {"inline": "0x0", "static": "0x40", "island": "0x80"},
            }},
        ),
        "Bytes": _record(24, 8, {
            "handle": _field(0, 8, "address_word"),
            "inline_address": _field(8, 8, "address_word"),
            "owner": _field(16, 8, "address_word"),
        }),
        "BytesHeader": _record(32, 8, {
            "external": _field(0, 8, "address_word"),
            "len": _field(8, 8, "i64"),
            "cap_flags": _field(16, 8, "u64", masks={"capacity": "0x7fffffffffffffff"}),
            "owner": _field(24, 8, "address_word"),
        }, discriminants={
            "storage": {
                "field": "external", "values": {"inline": "0x0"}, "default": "external",
            },
            "inline_allocation": {
                "field": "cap_flags", "mask": "0x8000000000000000",
                "values": {"absent": "0x0", "present": "0x8000000000000000"},
            },
        }),
        "BytesInlineStorage": _record(56, 8, {
            "header": _field(0, 32, "record", type="BytesHeader"),
            "inline_data": _field(32, 24, "bytes"),
        }),
        "Vec": _record(8, 8, {"handle": _field(0, 8, "address_word")}),
        "TypedBuffer": _abi_record(pointer_size, (
            ("data", "address_word"), ("len", "i64"), ("cap", "usize"),
            ("elem_size", "usize"), ("elem_align", "usize"), ("owner_arena", "address"),
            ("embedded_bytes", "usize"), ("version", "u32"), ("iter_pin", "u32"),
        )),
        "HashMap": _record(8, 8, {"header": _field(0, 8, "address_word")}),
        "MapHeader": _abi_record(pointer_size, (
            ("entries", "address_word"), ("slots", "address_word"),
            ("capacity", "i64"), ("length", "i64"), ("used", "i64"),
        )),
        "HashMapSlot": _record(8, 8, {"index": _field(0, 8, "i64")}, discriminants={
            "state": {"field": "index", "values": {
                "empty": "0xffffffffffffffff", "tombstone": "0xfffffffffffffffe",
            }},
        }),
        "SlotMap": _record(40, 8, {
            "values": _field(0, 8, "record", type="Vec"),
            "generations": _field(8, 8, "record", type="Vec"),
            "occupied": _field(16, 8, "record", type="Vec"),
            "free": _field(24, 8, "record", type="Vec"),
            "state": _field(32, 8, "address_word"),
        }),
        "SlotMapState": _record(8, 8, {"len": _field(0, 8, "i64")}),
        "SlotMapOccupancy": _record(8, 8, {"value": _field(0, 8, "i64")}, discriminants={
            "state": {"field": "value", "values": {"vacant": "0x0", "occupied": "0x1"}},
        }),
        "SlotMapGeneration": _record(8, 8, {"value": _field(0, 8, "i64")}, discriminants={
            "state": {"field": "value", "values": {"retired": "0x0"}},
        }),
        "SlotKey": _abi_record(pointer_size, (("index", "i64"), ("generation", "u64"))),
        "MutIsland": _abi_record(pointer_size, (("handle", "address"),)),
        "IslandHeader": _abi_record(pointer_size, (
            ("mode", "u32"), ("mgr_id", "u64"), ("chunk_mgr", "address"),
            ("pinned_fiber", "u64"), ("pin_depth", "u32"), ("island_refs", "u64"),
            ("imports", "address"), ("import_count", "usize"), ("import_capacity", "usize"),
            ("root", "address"), ("release_next", "address"),
        ), discriminants={
            "mode": {"field": "mode", "values": {"local_mut": "0x0", "frozen_ro": "0x1"}},
        }),
    }


def make_descriptor(build_id, target_triple):
    """Build a descriptor for an artifact and one of the canonical v1 triples."""
    if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
        raise ValidationError("$.build_id: expected a nonempty build identifier")
    if not isinstance(target_triple, str) or target_triple not in TARGETS:
        raise ValidationError(f"$.target.triple: unsupported target triple {target_triple!r}")
    pointer_width, layout_id = TARGETS[target_triple]
    return {
        "schema": SCHEMA,
        "build_id": build_id,
        "layout_id": layout_id,
        "target": {
            "triple": target_triple, "pointer_width": pointer_width, "endianness": "little",
        },
        "types": _types(pointer_width // 8),
    }


def _field_spans(fields, size, path):
    if not isinstance(fields, dict):
        raise ValidationError(f"{path}: expected an object")
    spans = []
    for name, field in fields.items():
        field_path = f"{path}.{name}"
        if not isinstance(field, dict):
            raise ValidationError(f"{field_path}: expected an object")
        offset, width = field.get("offset"), field.get("size")
        if type(offset) is not int or type(width) is not int:
            raise ValidationError(f"{field_path}: offset and size must be integers")
        if offset < 0 or width <= 0 or offset + width > size:
            raise ValidationError(f"{field_path}: field is out of bounds for a {size}-byte record")
        spans.append((offset, offset + width, field_path))
    return spans


def _check_overlap(spans):
    ordered = sorted(spans)
    for (_, end, left), (start, _, right) in zip(ordered, ordered[1:]):
        if start < end:
            raise ValidationError(f"overlapping fields: {left} and {right}")


def _validate_bounds(record, path):
    if not isinstance(record, dict):
        raise ValidationError(f"{path}: expected an object")
    size = record.get("size")
    if type(size) is not int or size <= 0:
        raise ValidationError(f"{path}.size: expected a positive integer")
    common = _field_spans(record.get("fields"), size, f"{path}.fields")
    _check_overlap(common)
    variants = record.get("variants", {})
    if not isinstance(variants, dict):
        raise ValidationError(f"{path}.variants: expected an object")
    for name, fields in variants.items():
        _check_overlap(common + _field_spans(fields, size, f"{path}.variants.{name}"))


def _match_layout(value, expected, path):
    if type(value) is not type(expected):
        raise ValidationError(f"{path}: expected {type(expected).__name__}")
    if isinstance(expected, dict):
        for key in expected:
            if key not in value:
                raise ValidationError(f"{path}.{key}: missing property")
            _match_layout(value[key], expected[key], f"{path}.{key}")
        for key in value:
            if key not in expected:
                raise ValidationError(f"{path}.{key}: unexpected property")
    elif value != expected:
        raise ValidationError(f"{path}: expected {expected!r} for this layout")


def validate_descriptor(descriptor, *, build_id=None):
    """Return the validated descriptor, optionally verifying the artifact build ID."""
    if not isinstance(descriptor, dict):
        raise ValidationError("$: expected an object")
    if descriptor.get("schema") != SCHEMA:
        raise ValidationError(f"$.schema: unsupported schema, expected {SCHEMA}")
    target = descriptor.get("target")
    if not isinstance(target, dict):
        raise ValidationError("$.target: expected an object")
    expected = make_descriptor(descriptor.get("build_id"), target.get("triple"))
    if descriptor.get("layout_id") != expected["layout_id"]:
        raise ValidationError(f"$.layout_id: unsupported layout ID for {target['triple']}")
    if build_id is not None and descriptor["build_id"] != build_id:
        raise ValidationError("$.build_id: does not match the artifact")
    _match_layout(target, expected["target"], "$.target")

    types = descriptor.get("types")
    if not isinstance(types, dict):
        raise ValidationError("$.types: expected an object")
    for name, record in types.items():
        _validate_bounds(record, f"$.types.{name}")
    _match_layout(descriptor, expected, "$")
    return descriptor


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON property {key!r}")
        result[key] = value
    return result


def _reject_constant(constant):
    raise ValidationError(f"invalid JSON constant {constant}")


def loads_descriptor(text, *, build_id=None):
    """Parse and validate a descriptor serialized as JSON."""
    try:
        descriptor = json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
        )
    except ValidationError:
        raise
    except (ValueError, RecursionError) as error:
        raise ValidationError(f"invalid JSON: {error}") from error
    return validate_descriptor(descriptor, build_id=build_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("descriptor", type=Path, help="path to a descriptor JSON file")
    parser.add_argument("--build-id", help="expected artifact build ID")
    args = parser.parse_args()
    try:
        loads_descriptor(args.descriptor.read_text(encoding="utf-8"), build_id=args.build_id)
    except (OSError, UnicodeError, ValidationError) as error:
        parser.exit(1, f"{args.descriptor}: {error}\n")


if __name__ == "__main__":
    main()
