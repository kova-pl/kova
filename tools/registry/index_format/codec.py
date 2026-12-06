"""Strict JSON and NDJSON codecs for Kova registry snapshots."""

from __future__ import annotations

from collections.abc import Mapping

from .canonical import canonical_json, strict_json_loads
from .errors import DigestMismatchError, JSONParseError, ValidationError
from .model import (
    FORMAT,
    LEGACY_FORMAT,
    Snapshot,
    normalize_sha256,
    package_from_mapping,
    package_to_mapping,
    snapshot_digest,
    snapshot_from_mapping,
    validate_epoch,
    validate_snapshot,
)


_HEADER_FIELDS = frozenset({"digest", "epoch", "format"})


def _split_ndjson_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _decode_text(data: str | bytes | bytearray) -> str:
    if isinstance(data, (bytes, bytearray)):
        try:
            return bytes(data).decode("utf-8")
        except UnicodeDecodeError as error:
            raise JSONParseError(
                f"input is not valid UTF-8: {error}",
                code="malformed_json",
            ) from error
    if not isinstance(data, str):
        raise TypeError("snapshot input must be str, bytes, or bytearray")
    return data


def parse_snapshot(data: str | bytes | bytearray) -> Snapshot:
    """Parse and validate a canonical JSON snapshot.

    Object member order and package order are not significant on input. The
    returned value is normalized and sorted.
    """
    value = strict_json_loads(data)
    return snapshot_from_mapping(value)


def serialize_snapshot(snapshot: Snapshot) -> str:
    """Serialize a snapshot as canonical JSON with one trailing newline."""
    canonical = validate_snapshot(snapshot)
    return canonical_json(canonical.to_mapping()) + "\n"


def serialize_snapshot_bytes(snapshot: Snapshot) -> bytes:
    return serialize_snapshot(snapshot).encode("utf-8")


def _line_error(line: int, error: ValidationError) -> ValidationError:
    return type(error)(
        error.message,
        path=f"line {line}: {error.path}",
        code=error.code,
    )


def parse_ndjson(data: str | bytes | bytearray) -> Snapshot:
    """Parse the NDJSON form: one snapshot header followed by package records."""
    text = _decode_text(data)
    if text.startswith("\ufeff"):
        raise JSONParseError(
            "a UTF-8 byte-order mark is not allowed",
            code="malformed_json",
        )
    lines = _split_ndjson_lines(text)
    if not lines:
        raise ValidationError(
            "NDJSON snapshot is empty; a snapshot header is required",
            code="invalid_ndjson",
        )
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            raise ValidationError(
                "blank NDJSON lines are not allowed",
                path=f"line {number}",
                code="invalid_ndjson",
            )

    try:
        header = strict_json_loads(lines[0])
    except JSONParseError as error:
        raise _line_error(1, error) from error
    if not isinstance(header, Mapping) or frozenset(header) != _HEADER_FIELDS:
        raise ValidationError(
            "the first NDJSON line must be an object with exactly digest, epoch, and format",
            path="line 1",
            code="invalid_ndjson_header",
        )
    declared_format = header["format"]
    if declared_format not in (FORMAT, LEGACY_FORMAT):
        raise ValidationError(
            f"unsupported index format {declared_format!r}; expected {FORMAT!r}",
            path="line 1.format",
            code="invalid_format",
        )
    try:
        epoch = validate_epoch(header["epoch"], path="line 1.epoch")
    except ValidationError as error:
        raise _line_error(1, error) from error
    try:
        declared_digest = normalize_sha256(
            header["digest"],
            path="line 1.digest",
        )
    except ValidationError as error:
        raise _line_error(1, error) from error

    packages = []
    for number, line in enumerate(lines[1:], start=2):
        try:
            value = strict_json_loads(line)
        except JSONParseError as error:
            raise _line_error(number, error) from error
        try:
            packages.append(
                package_from_mapping(
                    value,
                    path=f"line {number}",
                    source_format=declared_format,
                )
            )
        except ValidationError as error:
            raise
    snapshot = validate_snapshot(
        Snapshot(
            epoch=epoch,
            packages=tuple(packages),
            source_format=declared_format,
        )
    )
    actual_digest = snapshot_digest(snapshot)
    if declared_digest != actual_digest:
        raise DigestMismatchError(
            f"declared digest {declared_digest} does not match {actual_digest}",
            path="line 1.digest",
            code="digest_mismatch",
        )
    return snapshot


def serialize_ndjson(snapshot: Snapshot) -> str:
    """Serialize a snapshot as canonical NDJSON with one trailing newline."""
    canonical = validate_snapshot(snapshot)
    lines = [
        canonical_json(
            {
                "digest": canonical.digest,
                "epoch": canonical.epoch,
                "format": canonical.source_format or FORMAT,
            }
        )
    ]
    lines.extend(
        canonical_json(package_to_mapping(record))
        for record in canonical.packages
    )
    return "\n".join(lines) + "\n"


def serialize_ndjson_bytes(snapshot: Snapshot) -> bytes:
    return serialize_ndjson(snapshot).encode("utf-8")


def _looks_like_ndjson(data: str | bytes | bytearray) -> bool:
    text = _decode_text(data)
    lines = _split_ndjson_lines(text)
    first_line = lines[0] if lines else ""
    try:
        value = strict_json_loads(first_line)
    except (IndexError, JSONParseError):
        return False
    return isinstance(value, Mapping) and frozenset(value) == _HEADER_FIELDS


def parse_auto(data: str | bytes | bytearray) -> Snapshot:
    """Parse either canonical JSON or NDJSON based on the first record."""
    if _looks_like_ndjson(data):
        return parse_ndjson(data)
    return parse_snapshot(data)


def validate(data: str | bytes | bytearray) -> Snapshot:
    """Alias for :func:`parse_auto`, returning the canonical snapshot."""
    return parse_auto(data)


def canonicalize(data: str | bytes | bytearray, *, ndjson: bool = False) -> str:
    """Parse any accepted input and emit the selected canonical representation."""
    snapshot = parse_auto(data)
    return serialize_ndjson(snapshot) if ndjson else serialize_snapshot(snapshot)
