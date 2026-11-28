"""Strict JSON decoding and deterministic canonical JSON encoding."""

from __future__ import annotations

import json
from typing import Any, Callable

from .errors import DuplicateKeyError, JSONParseError, ValidationError


def _reject_constant(token: str) -> None:
    raise JSONParseError(
        f"non-finite JSON number {token!r} is not allowed",
        code="malformed_json",
    )


def _reject_float(token: str) -> None:
    raise JSONParseError(
        f"floating-point JSON number {token!r} is not allowed",
        code="malformed_json",
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(
                f"duplicate object member {key!r}",
                path="$",
                code="duplicate_key",
            )
        result[key] = value
    return result


def _check_strings(value: Any, path: str, visit: Callable[[str, str], None]) -> None:
    if isinstance(value, str):
        visit(value, path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_strings(item, f"{path}[{index}]", visit)
    elif isinstance(value, dict):
        for key, item in value.items():
            visit(key, f"{path}.<key>")
            _check_strings(item, f"{path}.{key}", visit)


def _validate_string(text: str, path: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValidationError(
            "JSON strings must contain Unicode scalar values",
            path=path,
            code="invalid_unicode",
        ) from error


def _recursion_error() -> JSONParseError:
    return JSONParseError(
        "JSON nesting exceeds the supported depth",
        code="malformed_json",
    )


def strict_json_loads(data: str | bytes | bytearray) -> Any:
    """Decode one strict JSON value, rejecting duplicate keys and non-finite numbers."""
    if isinstance(data, (bytes, bytearray)):
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError as error:
            raise JSONParseError(
                f"input is not valid UTF-8: {error}",
                code="malformed_json",
            ) from error
    elif isinstance(data, str):
        text = data
    else:
        raise TypeError("JSON input must be str, bytes, or bytearray")
    if text.startswith("\ufeff"):
        raise JSONParseError(
            "a UTF-8 byte-order mark is not allowed",
            code="malformed_json",
        )
    try:
        value = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_reject_float,
        )
    except DuplicateKeyError:
        raise
    except JSONParseError:
        raise
    except RecursionError as error:
        raise _recursion_error() from error
    except (json.JSONDecodeError, UnicodeError, ValueError) as error:
        raise JSONParseError(
            f"invalid JSON: {error}",
            code="malformed_json",
        ) from error
    try:
        _check_strings(value, "$", _validate_string)
    except RecursionError as error:
        raise _recursion_error() from error
    return value


def _sort_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sort_json(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_sort_json(item) for item in value]
    return value


def canonical_json(value: Any) -> str:
    """Encode a JSON-compatible value with sorted keys and no insignificant whitespace."""
    try:
        return json.dumps(
            _sort_json(value),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValidationError(
            f"value is not canonical JSON encodable: {error}",
            code="invalid_json_value",
        ) from error


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")
