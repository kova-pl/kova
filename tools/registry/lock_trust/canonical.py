"""Strict JSON, deterministic encoding, digest, and binary-text helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any

from ..index_format.canonical import (
    canonical_json as _canonical_json,
    canonical_json_bytes as _canonical_json_bytes,
    strict_json_loads as _strict_json_loads,
)
from ..index_format.errors import (
    DuplicateKeyError as _IndexDuplicateKeyError,
    IndexFormatError as _IndexFormatError,
    JSONParseError as _IndexJSONParseError,
    ValidationError as _IndexValidationError,
)
from .errors import (
    DuplicateKeyError,
    JSONParseError,
    ValidationError,
)


_BASE64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$", re.ASCII)
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$", re.ASCII)


def strict_json_loads(data: str | bytes | bytearray) -> Any:
    """Decode strict JSON, translating index-format failures to lock errors."""

    try:
        return _strict_json_loads(data)
    except _IndexDuplicateKeyError as error:
        raise DuplicateKeyError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error
    except _IndexJSONParseError as error:
        raise JSONParseError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error
    except _IndexFormatError as error:
        raise ValidationError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error


def canonical_json(value: Any) -> str:
    """Encode a JSON-compatible value with sorted member names and no whitespace."""

    try:
        return _canonical_json(value)
    except _IndexValidationError as error:
        raise ValidationError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def merge_input(payload: str | bytes | bytearray | Any) -> bytes:
    """Return canonical payload bytes for bytes, text, or JSON-compatible values."""

    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return canonical_json_bytes(payload)


def sha256_bytes(data: bytes | bytearray | memoryview) -> str:
    return "sha256:" + hashlib.sha256(bytes(data)).hexdigest()


def sha256_digest(data: str | bytes | bytearray | memoryview) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return sha256_bytes(data)


def sha256_hex(data: bytes | bytearray | memoryview) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def encode_base64url(data: bytes | bytearray | memoryview) -> str:
    return base64.urlsafe_b64encode(bytes(data)).rstrip(b"=").decode("ascii")


def decode_base64url(
    text: str,
    *,
    path: str = "$",
    code: str = "invalid_base64",
) -> bytes:
    """Decode unpadded (or normally padded) URL-safe base64 strictly."""

    if not isinstance(text, str):
        raise ValidationError("expected a base64url string", path=path, code=code)
    if not text or _BASE64URL_RE.fullmatch(text) is None:
        raise ValidationError("invalid base64url text", path=path, code=code)
    body = text.rstrip("=")
    if not body or len(body) % 4 == 1:
        raise ValidationError("invalid base64url length", path=path, code=code)
    padding = "=" * ((4 - len(body) % 4) % 4)
    try:
        decoded = base64.b64decode(
            (body + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (ValueError, binascii.Error) as error:
        raise ValidationError(
            "invalid base64url text",
            path=path,
            code=code,
        ) from error
    return decoded


def binary_from_text(
    text: str,
    *,
    length: int,
    path: str = "$",
    code: str = "invalid_binary",
) -> bytes:
    """Decode either lowercase/uppercase hex or URL-safe base64 for fixed bytes."""

    if not isinstance(text, str):
        raise ValidationError("expected an encoded byte string", path=path, code=code)
    if len(text) == length * 2 and _HEX_RE.fullmatch(text):
        try:
            return bytes.fromhex(text)
        except ValueError as error:
            raise ValidationError(
                "invalid hexadecimal byte string",
                path=path,
                code=code,
            ) from error
    data = decode_base64url(text, path=path, code=code)
    if len(data) != length:
        raise ValidationError(
            f"expected exactly {length} decoded bytes",
            path=path,
            code=code,
        )
    return data


def normalize_binary_text(
    text: str,
    *,
    length: int,
    path: str = "$",
    code: str = "invalid_binary",
) -> str:
    """Return canonical unpadded base64url for fixed-length key or signature bytes."""

    return encode_base64url(binary_from_text(text, length=length, path=path, code=code))


__all__ = [
    "binary_from_text",
    "canonical_json",
    "canonical_json_bytes",
    "decode_base64url",
    "encode_base64url",
    "merge_input",
    "normalize_binary_text",
    "sha256_bytes",
    "sha256_digest",
    "sha256_hex",
    "strict_json_loads",
]
