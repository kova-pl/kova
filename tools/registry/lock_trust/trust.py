"""Trust-store, Ed25519 signature, and signed-payload verification support."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from typing import Any

from ..index_format import PackageRecord, Snapshot, validate_snapshot
from ..index_format.errors import IndexFormatError
from .canonical import (
    binary_from_text,
    canonical_json,
    canonical_json_bytes,
    encode_base64url,
    normalize_binary_text,
    sha256_bytes,
    strict_json_loads,
)
from .errors import (
    ExpiredKeyError,
    MissingSignatureError,
    RevokedKeyError,
    SignatureMismatchError,
    UnknownKeyError,
    ValidationError,
    VerificationError,
)
from .model import (
    SUPPORTED_SIGNATURE_ALGORITHMS,
    LockedPackage,
    Lockfile,
    SignatureMetadata,
    _legacy_package_payload_bytes,
    canonical_index_payload,
    canonical_signing_payload,
    validate_key_id,
    validate_lockfile,
    validate_signature_metadata,
)


TRUST_FORMAT = "kova.registry.trust/v1"
KEY_STATUSES = ("active", "revoked", "expired")
_LEGACY_TRUST_FORMAT = "kovar.registry.trust/v1"
_PUBLIC_KEY_BYTES = 32
_SIGNATURE_BYTES = 64


def _fail(message: str, path: str, code: str) -> ValidationError:
    return ValidationError(message, path=path, code=code)


def _wrap_index_error(error: IndexFormatError) -> ValidationError:
    return ValidationError(error.message, path=error.path, code=error.code)


def _object(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _fail("expected a JSON object", path, "invalid_type")
    return value


def _exact_fields(
    value: Mapping[str, Any],
    *,
    required: Iterable[str],
    optional: Iterable[str] = (),
    path: str,
) -> None:
    required_set = set(required)
    optional_set = set(optional)
    present = set(value)
    missing = sorted(required_set - present)
    if missing:
        raise _fail(f"missing required field {missing[0]!r}", path, "missing_field")
    unknown = sorted(present - required_set - optional_set)
    if unknown:
        raise _fail(f"unknown field {unknown[0]!r}", path, "unknown_field")


def _string(value: Any, path: str, code: str = "invalid_type") -> str:
    if not isinstance(value, str):
        raise _fail("expected a string", path, code)
    return value


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise _fail("expected an array", path, "invalid_type")
    return value


def _datetime(value: datetime, *, path: str = "now") -> datetime:
    if value.tzinfo is None:
        raise _fail("timestamps must include a timezone", path, "invalid_timestamp")
    try:
        return value.astimezone(timezone.utc)
    except OverflowError as error:
        raise _fail(
            "timestamp is outside the supported UTC range",
            path,
            "invalid_timestamp",
        ) from error


def parse_timestamp(value: str, *, path: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value:
        raise _fail("expected an RFC 3339 timestamp", path, "invalid_timestamp")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise _fail(
            f"invalid RFC 3339 timestamp {value!r}",
            path,
            "invalid_timestamp",
        ) from error
    return _datetime(parsed, path=path)


def format_timestamp(value: datetime, *, path: str = "timestamp") -> str:
    normalized = _datetime(value, path=path)
    text = normalized.isoformat()
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    return text


def normalize_timestamp(value: str, *, path: str = "timestamp") -> str:
    return format_timestamp(parse_timestamp(value, path=path), path=path)


def coerce_now(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return _datetime(value)
    if isinstance(value, str):
        return parse_timestamp(value, path="now")
    raise _fail("now must be a datetime, RFC 3339 string, or None", "now", "invalid_timestamp")


@dataclass(frozen=True, slots=True)
class TrustedKey:
    """One Ed25519 public key and its publication status."""

    key_id: str
    public_key: str
    algorithm: str = "ed25519"
    status: str = "active"
    expires_at: str | None = None
    comment: str | None = None
    _legacy_store_format: bool = field(default=False, kw_only=True, repr=False, compare=False)

    @property
    def public_key_bytes(self) -> bytes:
        if isinstance(self.public_key, (bytes, bytearray, memoryview)):
            raw = bytes(self.public_key)
            if len(raw) != _PUBLIC_KEY_BYTES:
                raise ValidationError(
                    "expected exactly 32 public-key bytes",
                    path="public_key",
                    code="invalid_public_key",
                )
            return raw
        return binary_from_text(
            self.public_key,
            length=_PUBLIC_KEY_BYTES,
            path="public_key",
            code="invalid_public_key",
        )

    @property
    def fingerprint(self) -> str:
        return sha256_bytes(self.public_key_bytes)

    def effective_status(self, now: datetime | str | None = None) -> str:
        if self.status not in KEY_STATUSES:
            raise _fail(
                f"key status must be one of {', '.join(KEY_STATUSES)}",
                "status",
                "invalid_key_status",
            )
        if self.status == "revoked":
            return "revoked"
        if self.status == "expired":
            return "expired"
        if self.expires_at is not None:
            if parse_timestamp(self.expires_at, path="expires_at") <= coerce_now(now):
                return "expired"
        return "active"

    def is_active(self, now: datetime | str | None = None) -> bool:
        return self.effective_status(now) == "active"

    def to_mapping(self) -> dict[str, Any]:
        public_key = (
            encode_base64url(self.public_key)
            if isinstance(self.public_key, (bytes, bytearray, memoryview))
            else self.public_key
        )
        result: dict[str, Any] = {
            "algorithm": self.algorithm,
            "key_id": self.key_id,
            "public_key": public_key,
            "status": self.status,
        }
        if self.expires_at is not None:
            result["expires_at"] = self.expires_at
        if self.comment is not None:
            result["comment"] = self.comment
        return result


SignerKey = TrustedKey


def validate_trusted_key(
    key: TrustedKey,
    *,
    path: str = "key",
) -> TrustedKey:
    if not isinstance(key, TrustedKey):
        raise _fail("expected a TrustedKey value", path, "invalid_type")
    key_id = validate_key_id(key.key_id, path=path + ".key_id")
    algorithm = _string(
        key.algorithm,
        path + ".algorithm",
        "invalid_signature_algorithm",
    )
    if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
        raise _fail(
            f"unsupported key algorithm {algorithm!r}",
            path + ".algorithm",
            "invalid_signature_algorithm",
        )
    if isinstance(key.public_key, (bytes, bytearray, memoryview)):
        raw_public_key = bytes(key.public_key)
        if len(raw_public_key) != _PUBLIC_KEY_BYTES:
            raise _fail(
                "expected exactly 32 public-key bytes",
                path + ".public_key",
                "invalid_public_key",
            )
        public_key = encode_base64url(raw_public_key)
    else:
        try:
            public_key = normalize_binary_text(
                key.public_key,
                length=_PUBLIC_KEY_BYTES,
                path=path + ".public_key",
                code="invalid_public_key",
            )
        except ValidationError:
            raise
    if _decode_public_key(public_key) is None:
        raise _fail(
            "public key is not a valid Ed25519 point",
            path + ".public_key",
            "invalid_public_key",
        )
    status = _string(key.status, path + ".status", "invalid_key_status")
    if status not in KEY_STATUSES:
        raise _fail(
            f"key status must be one of {', '.join(KEY_STATUSES)}",
            path + ".status",
            "invalid_key_status",
        )
    expires_at = (
        normalize_timestamp(key.expires_at, path=path + ".expires_at")
        if key.expires_at is not None
        else None
    )
    comment: str | None = None
    if key.comment is not None:
        comment = _string(key.comment, path + ".comment", "invalid_comment")
        if not comment or len(comment) > 1024:
            raise _fail(
                "key comment must contain 1-1024 characters",
                path + ".comment",
                "invalid_comment",
            )
        if comment != comment.strip() or any(
            ord(character) < 0x20 or ord(character) == 0x7F
            for character in comment
        ):
            raise _fail(
                "key comment must be trimmed and contain no control characters",
                path + ".comment",
                "invalid_comment",
            )
        try:
            comment.encode("utf-8")
        except UnicodeEncodeError as error:
            raise _fail(
                "key comment must contain Unicode scalar values",
                path + ".comment",
                "invalid_unicode",
            ) from error
    return TrustedKey(
        key_id=key_id,
        public_key=public_key,
        algorithm=algorithm,
        status=status,
        expires_at=expires_at,
        comment=comment,
        _legacy_store_format=key._legacy_store_format,
    )


def trusted_key_from_mapping(
    value: Any,
    *,
    path: str = "key",
) -> TrustedKey:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("key_id", "public_key"),
        optional=("algorithm", "status", "expires_at", "comment"),
        path=path,
    )
    key_id = _string(obj["key_id"], path + ".key_id", "invalid_signature_key_id")
    algorithm = (
        _string(obj["algorithm"], path + ".algorithm", "invalid_signature_algorithm")
        if "algorithm" in obj
        else (
            key_id.split(":", 1)[0]
            if ":" in key_id
            else "ed25519"
        )
    )
    return validate_trusted_key(
        TrustedKey(
            key_id=key_id,
            public_key=_string(obj["public_key"], path + ".public_key", "invalid_public_key"),
            algorithm=algorithm,
            status=(
                _string(obj["status"], path + ".status", "invalid_key_status")
                if "status" in obj
                else "active"
            ),
            expires_at=(
                _string(obj["expires_at"], path + ".expires_at", "invalid_timestamp")
                if "expires_at" in obj
                else None
            ),
            comment=(
                _string(obj["comment"], path + ".comment", "invalid_comment")
                if "comment" in obj
                else None
            ),
        ),
        path=path,
    )


@dataclass(frozen=True, slots=True)
class TrustStore:
    """A deterministic key ring used to authenticate signed registry data."""

    keys: tuple[TrustedKey, ...]
    _legacy_format: bool | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self._legacy_format is not None or isinstance(self.keys, (str, bytes, bytearray)):
            return
        try:
            keys = tuple(self.keys)
        except TypeError:
            return  # Report malformed collections during validation.
        object.__setattr__(self, "keys", keys)
        # Infer the format once for stores reassembled from legacy keys.
        object.__setattr__(
            self,
            "_legacy_format",
            bool(keys) and all(
                isinstance(key, TrustedKey) and key._legacy_store_format
                for key in keys
            ),
        )

    @property
    def format(self) -> str:
        return _LEGACY_TRUST_FORMAT if self._legacy_format else TRUST_FORMAT

    @property
    def digest(self) -> str:
        canonical = validate_trust_store(self)
        return sha256_bytes(canonical_json_bytes(canonical.body()))

    def body(self) -> dict[str, Any]:
        canonical = validate_trust_store(self)
        return _trust_store_body(canonical.keys, canonical.format)

    def to_mapping(self) -> dict[str, Any]:
        return validate_trust_store(self).body()

    def key(self, key_id: str) -> TrustedKey:
        for key in self.keys:
            if key.key_id == key_id:
                return key
        raise UnknownKeyError(
            f"signer key {key_id!r} is not trusted",
            path="key_id",
            code="unknown_key",
        )

    def verify_key(
        self,
        key_id: str,
        *,
        now: datetime | str | None = None,
    ) -> TrustedKey:
        key = self.key(key_id)
        status = key.effective_status(now)
        if status == "revoked":
            raise RevokedKeyError(
                f"signer key {key_id!r} is revoked",
                path="key_id",
                code="revoked_key",
            )
        if status == "expired":
            raise ExpiredKeyError(
                f"signer key {key_id!r} is expired",
                path="key_id",
                code="expired_key",
            )
        return key

    def active_keys(self, *, now: datetime | str | None = None) -> tuple[TrustedKey, ...]:
        return tuple(
            key
            for key in sorted(self.keys, key=lambda item: item.key_id)
            if key.is_active(now)
        )

    def with_key(
        self,
        key: TrustedKey,
        *,
        replace_existing: bool = False,
    ) -> "TrustStore":
        checked = validate_trusted_key(key)
        keys = list(self.keys)
        for index, existing in enumerate(keys):
            if existing.key_id == checked.key_id:
                if not replace_existing:
                    raise _fail(
                        f"trusted key {checked.key_id!r} already exists",
                        "key_id",
                        "duplicate_key_id",
                    )
                keys[index] = checked
                break
        else:
            keys.append(checked)
        return validate_trust_store(replace(self, keys=tuple(keys)))

    def without_key(self, key_id: str) -> "TrustStore":
        self.key(key_id)
        return validate_trust_store(
            replace(
                self, keys=tuple(key for key in self.keys if key.key_id != key_id)
            )
        )

    def revoke(self, key_id: str) -> "TrustStore":
        key = self.key(key_id)
        return self.with_key(
            replace(key, status="revoked"),
            replace_existing=True,
        )

    def expire(self, key_id: str) -> "TrustStore":
        key = self.key(key_id)
        return self.with_key(
            replace(key, status="expired"),
            replace_existing=True,
        )

    @classmethod
    def from_mapping(
        cls,
        value: Any,
        **options: Any,
    ) -> "TrustStore":
        return trust_store_from_mapping(value, **options)

    @classmethod
    def parse(cls, data: str | bytes | bytearray) -> "TrustStore":
        return parse_trust_store(data)

    @classmethod
    def load(cls, path: str) -> "TrustStore":
        return load_trust_store(path)

    @classmethod
    def from_file(cls, path: str) -> "TrustStore":
        return load_trust_store(path)

    def serialize(self) -> str:
        return serialize_trust_store(self)

    def dump(self, path: str) -> None:
        dump_trust_store(self, path)

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())

    def verify(
        self,
        payload: str | bytes | bytearray | Any,
        signature: SignatureMetadata,
        *,
        now: datetime | str | None = None,
    ) -> TrustedKey:
        return verify_signature(
            payload,
            signature,
            self,
            now=now,
        )

    def __iter__(self):
        return iter(self.keys)

    def __len__(self) -> int:
        return len(self.keys)

    def __contains__(self, key_id: object) -> bool:
        return any(key.key_id == key_id for key in self.keys)


KeyRing = TrustStore
TrustStoreModel = TrustStore


def _trust_store_body(keys: tuple[TrustedKey, ...], trust_format: str) -> dict[str, Any]:
    return {
        "format": trust_format,
        "keys": [key.to_mapping() for key in keys],
    }


def validate_trust_store(
    store: TrustStore,
    *,
    path: str = "trust_store",
) -> TrustStore:
    if not isinstance(store, TrustStore):
        raise _fail("expected a TrustStore value", path, "invalid_type")
    if isinstance(store.keys, (str, bytes, bytearray)):
        raise _fail("expected a collection of trusted keys", path + ".keys", "invalid_type")
    try:
        values = tuple(store.keys)
    except TypeError as error:
        raise _fail("expected a collection of trusted keys", path + ".keys", "invalid_type") from error
    keys: list[TrustedKey] = []
    seen: set[str] = set()
    for index, key in enumerate(values):
        item = validate_trusted_key(key, path=f"{path}.keys[{index}]")
        if store._legacy_format and not item._legacy_store_format:
            # Keep the format when callers reassemble a store from its keys.
            item = replace(item, _legacy_store_format=True)
        if item.key_id in seen:
            raise _fail(
                f"duplicate trusted key {item.key_id!r}",
                f"{path}.keys[{index}].key_id",
                "duplicate_key_id",
            )
        seen.add(item.key_id)
        keys.append(item)
    keys.sort(key=lambda item: item.key_id)
    return TrustStore(keys=tuple(keys), _legacy_format=store._legacy_format)


def trust_store_from_mapping(
    value: Any,
    *,
    path: str = "trust_store",
) -> TrustStore:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("format", "keys"),
        optional=("digest",),
        path=path,
    )
    declared_format = _string(obj["format"], path + ".format", "invalid_format")
    if declared_format not in (TRUST_FORMAT, _LEGACY_TRUST_FORMAT):
        raise _fail(
            f"unsupported trust format {declared_format!r}; expected {TRUST_FORMAT!r}",
            path + ".format",
            "invalid_format",
        )
    keys = tuple(
        trusted_key_from_mapping(item, path=f"{path}.keys[{index}]")
        for index, item in enumerate(_list(obj["keys"], path + ".keys"))
    )
    store = validate_trust_store(
        TrustStore(keys=keys, _legacy_format=declared_format == _LEGACY_TRUST_FORMAT),
        path=path,
    )
    if "digest" in obj:
        from ..index_format import normalize_sha256

        try:
            declared = normalize_sha256(
                _string(obj["digest"], path + ".digest", "invalid_digest"),
                path=path + ".digest",
            )
        except IndexFormatError as error:
            raise _wrap_index_error(error) from error
        if declared != store.digest:
            from .errors import DigestMismatchError

            raise DigestMismatchError(
                f"declared digest {declared} does not match {store.digest}",
                path=path + ".digest",
                code="digest_mismatch",
            )
    return store


def parse_trust_store(data: str | bytes | bytearray) -> TrustStore:
    return trust_store_from_mapping(strict_json_loads(data))


def serialize_trust_store(store: TrustStore) -> str:
    canonical = validate_trust_store(store)
    return canonical_json_bytes(canonical.body()).decode("utf-8") + "\n"


def serialize_trust_store_bytes(store: TrustStore) -> bytes:
    return serialize_trust_store(store).encode("utf-8")


def load_trust_store(path: str) -> TrustStore:
    return parse_trust_store(Path(path).read_bytes())


def dump_trust_store(store: TrustStore, path: str) -> None:
    Path(path).write_bytes(serialize_trust_store_bytes(store))


# ---------------------------------------------------------------------------
# Ed25519 (RFC 8032), implemented with the standard library only.


_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_D2 = 2 * _D % _P
_I = pow(2, (_P - 1) // 4, _P)
_IDENTITY = (0, 1)
_EXT_IDENTITY = (0, 1, 1, 0)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return 0 if sign == 0 else None
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _I % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decode_point(encoded: bytes) -> tuple[int, int] | None:
    if len(encoded) != 32:
        return None
    value = int.from_bytes(encoded, "little")
    sign = value >> 255
    y = value & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y)


def _encode_point(point: tuple[int, int]) -> bytes:
    x, y = point
    value = y | ((x & 1) << 255)
    return value.to_bytes(32, "little")


def _to_extended(point: tuple[int, int]) -> tuple[int, int, int, int]:
    x, y = point
    return (x, y, 1, x * y % _P)


def _from_extended(
    point: tuple[int, int, int, int],
) -> tuple[int, int]:
    x, y, z, _ = point
    inverse = pow(z, _P - 2, _P)
    return (x * inverse % _P, y * inverse % _P)


def _extended_add(
    left: tuple[int, int, int, int],
    right: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = left
    x2, y2, z2, t2 = right
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * _D2 * t2 % _P
    d = 2 * z1 * z2 % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (
        e * f % _P,
        g * h % _P,
        f * g % _P,
        e * h % _P,
    )


def _extended_equal(
    left: tuple[int, int, int, int],
    right: tuple[int, int, int, int],
) -> bool:
    x1, y1, z1, _ = left
    x2, y2, z2, _ = right
    return (
        x1 * z2 % _P == x2 * z1 % _P
        and y1 * z2 % _P == y2 * z1 % _P
    )


def _scalar_mult_extended(
    point: tuple[int, int, int, int],
    scalar: int,
) -> tuple[int, int, int, int]:
    result = _EXT_IDENTITY
    addend = point
    value = int(scalar)
    while value:
        if value & 1:
            result = _extended_add(result, addend)
        addend = _extended_add(addend, addend)
        value >>= 1
    return result


def _scalar_mult(point: tuple[int, int], scalar: int) -> tuple[int, int]:
    return _from_extended(
        _scalar_mult_extended(_to_extended(point), scalar)
    )


def _base_point() -> tuple[int, int]:
    y = 4 * pow(5, _P - 2, _P) % _P
    x = _recover_x(y, 0)
    if x is None:
        raise AssertionError("Ed25519 base point is invalid")
    return (x, y)


_BASE = _base_point()
_BASE_EXTENDED = _to_extended(_BASE)


def _clamp_scalar(digest: bytes) -> int:
    scalar = int.from_bytes(digest[:32], "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar


def _decode_public_key(public_key: str | bytes) -> tuple[int, int] | None:
    if isinstance(public_key, str):
        try:
            raw = binary_from_text(
                public_key,
                length=_PUBLIC_KEY_BYTES,
                path="public_key",
                code="invalid_public_key",
            )
        except ValidationError:
            return None
    else:
        raw = bytes(public_key)
    if len(raw) != _PUBLIC_KEY_BYTES:
        return None
    point = _decode_point(raw)
    if point is None:
        return None
    if _scalar_mult(point, 8) == _IDENTITY:
        return None
    return point


def _seed_bytes(seed: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(seed, str):
        raw = binary_from_text(
            seed,
            length=32,
            path="seed",
            code="invalid_private_key",
        )
    else:
        raw = bytes(seed)
    if len(raw) != 32:
        raise ValidationError(
            "an Ed25519 seed must contain exactly 32 bytes",
            path="seed",
            code="invalid_private_key",
        )
    return raw


def _message_bytes(message: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(message, str):
        return message.encode("utf-8")
    return bytes(message)


def ed25519_public_key(
    seed: bytes | bytearray | memoryview | str,
) -> bytes:
    raw = _seed_bytes(seed)
    digest = hashlib.sha512(raw).digest()
    scalar = _clamp_scalar(digest)
    return _encode_point(
        _from_extended(_scalar_mult_extended(_BASE_EXTENDED, scalar))
    )


def ed25519_sign(
    seed: bytes | bytearray | memoryview | str,
    message: bytes | bytearray | memoryview | str,
) -> bytes:
    raw_seed = _seed_bytes(seed)
    payload = _message_bytes(message)
    digest = hashlib.sha512(raw_seed).digest()
    scalar = _clamp_scalar(digest)
    prefix = digest[32:]
    public_key = _encode_point(
        _from_extended(_scalar_mult_extended(_BASE_EXTENDED, scalar))
    )
    nonce = int.from_bytes(hashlib.sha512(prefix + payload).digest(), "little") % _L
    encoded_r = _encode_point(
        _from_extended(_scalar_mult_extended(_BASE_EXTENDED, nonce))
    )
    challenge = int.from_bytes(
        hashlib.sha512(encoded_r + public_key + payload).digest(),
        "little",
    ) % _L
    response = (nonce + challenge * scalar) % _L
    return encoded_r + response.to_bytes(32, "little")


def ed25519_verify(
    public_key: bytes | bytearray | memoryview | str,
    message: bytes | bytearray | memoryview | str,
    signature: bytes | bytearray | memoryview | str,
) -> bool:
    point = _decode_public_key(public_key)
    if point is None:
        return False
    if isinstance(signature, str):
        try:
            raw_signature = binary_from_text(
                signature,
                length=_SIGNATURE_BYTES,
                path="signature",
                code="invalid_signature",
            )
        except ValidationError:
            return False
    else:
        raw_signature = bytes(signature)
    if len(raw_signature) != _SIGNATURE_BYTES:
        return False
    encoded_r = raw_signature[:32]
    response = int.from_bytes(raw_signature[32:], "little")
    if response >= _L:
        return False
    r_point = _decode_point(encoded_r)
    if r_point is None:
        return False
    if isinstance(public_key, str):
        raw_public = binary_from_text(
            public_key,
            length=_PUBLIC_KEY_BYTES,
            path="public_key",
            code="invalid_public_key",
        )
    else:
        raw_public = bytes(public_key)
    challenge = int.from_bytes(
        hashlib.sha512(encoded_r + raw_public + _message_bytes(message)).digest(),
        "little",
    ) % _L
    return _extended_equal(
        _scalar_mult_extended(_BASE_EXTENDED, response),
        _extended_add(
            _to_extended(r_point),
            _scalar_mult_extended(_to_extended(point), challenge),
        ),
    )


@dataclass(frozen=True, slots=True)
class SigningKey:
    """A local Ed25519 seed used by lock tooling, never serialized by locks."""

    key_id: str
    seed: bytes
    algorithm: str = "ed25519"

    def __post_init__(self) -> None:
        validate_key_id(self.key_id)
        if self.algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
            raise _fail(
                f"unsupported signing algorithm {self.algorithm!r}",
                "algorithm",
                "invalid_signature_algorithm",
            )
        raw = bytes(self.seed)
        if len(raw) != 32:
            raise _fail(
                "an Ed25519 seed must contain exactly 32 bytes",
                "seed",
                "invalid_private_key",
            )
        object.__setattr__(self, "seed", raw)

    def __repr__(self) -> str:
        return (
            f"SigningKey(key_id={self.key_id!r}, "
            f"algorithm={self.algorithm!r})"
        )

    @property
    def public_key_bytes(self) -> bytes:
        return ed25519_public_key(self.seed)

    @property
    def public_key(self) -> str:
        return encode_base64url(self.public_key_bytes)

    @property
    def public_key_b64(self) -> str:
        return self.public_key

    def sign(self, payload: str | bytes | bytearray | Any) -> SignatureMetadata:
        data = canonical_signing_payload(payload)
        return SignatureMetadata(
            algorithm=self.algorithm,
            key_id=self.key_id,
            value=encode_base64url(ed25519_sign(self.seed, data)),
        )

    def sign_bytes(self, payload: bytes | bytearray | memoryview) -> bytes:
        return ed25519_sign(self.seed, bytes(payload))

    def trusted_key(
        self,
        *,
        status: str = "active",
        expires_at: str | None = None,
        comment: str | None = None,
    ) -> TrustedKey:
        return validate_trusted_key(
            TrustedKey(
                key_id=self.key_id,
                public_key=self.public_key,
                algorithm=self.algorithm,
                status=status,
                expires_at=expires_at,
                comment=comment,
            )
        )

    @classmethod
    def from_seed(
        cls,
        seed: bytes | bytearray | str,
        *,
        key_id: str,
        algorithm: str = "ed25519",
    ) -> "SigningKey":
        if isinstance(seed, str):
            raw = binary_from_text(
                seed,
                length=32,
                path="seed",
                code="invalid_private_key",
            )
        else:
            raw = bytes(seed)
        return cls(key_id=key_id, seed=raw, algorithm=algorithm)

    @classmethod
    def from_private_key(
        cls,
        private_key: bytes | bytearray | str,
        *,
        key_id: str,
        algorithm: str = "ed25519",
    ) -> "SigningKey":
        return cls.from_seed(
            private_key,
            key_id=key_id,
            algorithm=algorithm,
        )

    @classmethod
    def from_file(
        cls,
        path: str,
        *,
        key_id: str | None = None,
        algorithm: str = "ed25519",
    ) -> "SigningKey":
        text = Path(path).read_text(encoding="utf-8").strip()
        if not text:
            raise _fail("signing key file is empty", str(path), "invalid_private_key")
        if text.startswith("{"):
            value = strict_json_loads(text)
            obj = _object(value, str(path))
            _exact_fields(
                obj,
                required=("private_key",),
                optional=("key_id", "algorithm"),
                path=str(path),
            )
            resolved_key_id = key_id or obj.get("key_id")
            if not isinstance(resolved_key_id, str):
                raise _fail(
                    "signing key JSON must contain key_id when --key-id is omitted",
                    str(path),
                    "missing_key_id",
                )
            resolved_algorithm = (
                _string(obj["algorithm"], str(path) + ".algorithm")
                if "algorithm" in obj
                else algorithm
            )
            return cls.from_seed(
                _string(obj["private_key"], str(path) + ".private_key"),
                key_id=resolved_key_id,
                algorithm=resolved_algorithm,
            )
        if key_id is None:
            raise _fail(
                "a --key-id is required for a plain signing key file",
                str(path),
                "missing_key_id",
            )
        return cls.from_seed(text, key_id=key_id, algorithm=algorithm)


Ed25519SigningKey = SigningKey


def load_signing_key(path: str, *, key_id: str | None = None) -> SigningKey:
    return SigningKey.from_file(path, key_id=key_id)


def sign_payload(
    payload: str | bytes | bytearray | Any,
    signer: SigningKey,
) -> SignatureMetadata:
    if not isinstance(signer, SigningKey):
        raise _fail("expected a SigningKey value", "signer", "invalid_type")
    return signer.sign(payload)


def verify_signature(
    payload: str | bytes | bytearray | Any,
    signature: SignatureMetadata,
    trust_store: TrustStore,
    *,
    now: datetime | str | None = None,
) -> TrustedKey:
    """Verify one detached signature over canonical payload bytes."""

    store = validate_trust_store(trust_store)
    checked_signature = validate_signature_metadata(signature)
    key = store.verify_key(checked_signature.key_id, now=now)
    if key.algorithm != checked_signature.algorithm:
        raise SignatureMismatchError(
            "signature algorithm does not match the trusted key algorithm",
            path="signature.algorithm",
            code="signature_algorithm_mismatch",
        )
    data = canonical_signing_payload(payload)
    valid = ed25519_verify(
        key.public_key_bytes,
        data,
        checked_signature.value,
    )
    # Detached package signatures may predate the rename. Raw bytes and
    # mappings are always verified exactly as supplied.
    if not valid and (
        isinstance(payload, PackageRecord)
        or (isinstance(payload, LockedPackage) and not payload._uses_legacy_payload())
    ):
        valid = ed25519_verify(
            key.public_key_bytes,
            _legacy_package_payload_bytes(payload),
            checked_signature.value,
        )
    if not valid:
        raise SignatureMismatchError(
            "signature does not match the canonical payload",
            path="signature.value",
            code="signature_mismatch",
        )
    return key


def verify_locked_package(
    package: LockedPackage,
    trust_store: TrustStore,
    *,
    now: datetime | str | None = None,
) -> TrustedKey:
    from .model import validate_locked_package

    canonical = validate_locked_package(package)
    if canonical.signature is None:
        raise MissingSignatureError(
            "locked package has no signature metadata",
            path="signature",
            code="missing_signature",
        )
    key = verify_signature(
        canonical,
        canonical.signature,
        trust_store,
        now=now,
    )
    if key.key_id != canonical.source.signature_key_id:
        raise SignatureMismatchError(
            "signature key ID does not match source.signature_key_id",
            path="signature.key_id",
            code="signer_mismatch",
        )
    return key


def verify_index_package(
    record: PackageRecord,
    signature: SignatureMetadata,
    trust_store: TrustStore,
    *,
    now: datetime | str | None = None,
) -> TrustedKey:
    checked = validate_signature_metadata(signature)
    if checked.key_id != record.source.signature_key_id:
        raise SignatureMismatchError(
            "signature key ID does not match source.signature_key_id",
            path="signature.key_id",
            code="signer_mismatch",
        )
    return verify_signature(
        record,
        checked,
        trust_store,
        now=now,
    )


@dataclass(frozen=True, slots=True)
class VerificationResult:
    """A deterministic, JSON-serializable verification report."""

    kind: str
    digest: str
    packages: tuple[str, ...] = ()
    key_ids: tuple[str, ...] = ()
    index_digest: str | None = None
    signed: bool = True

    @property
    def ok(self) -> bool:
        return True

    @property
    def valid(self) -> bool:
        return True

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "digest": self.digest,
            "key_ids": list(self.key_ids),
            "kind": self.kind,
            "ok": True,
            "packages": list(self.packages),
            "signed": self.signed,
        }
        if self.index_digest is not None:
            result["index_digest"] = self.index_digest
        return result

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())


def verify_lockfile(
    lockfile: Lockfile,
    trust_store: TrustStore,
    *,
    now: datetime | str | None = None,
    require_signatures: bool = True,
) -> VerificationResult:
    canonical = validate_lockfile(
        lockfile,
        require_signatures=require_signatures,
    )
    key_ids: set[str] = set()
    packages: list[str] = []
    signed = False
    for index, package in enumerate(canonical.packages):
        packages.append(f"{package.name}@{package.version}")
        if package.signature is None:
            if require_signatures:
                raise MissingSignatureError(
                    "locked package has no signature metadata",
                    path=f"lockfile.packages[{index}].signature",
                    code="missing_signature",
                )
            continue
        key = verify_locked_package(package, trust_store, now=now)
        key_ids.add(key.key_id)
        signed = True
    return VerificationResult(
        kind="lockfile",
        digest=canonical.digest,
        packages=tuple(packages),
        key_ids=tuple(sorted(key_ids)),
        index_digest=canonical.index_digest,
        signed=signed,
    )


def _signature_mapping_key(
    key: object,
    *,
    snapshot: Snapshot,
) -> tuple[str, str | None]:
    if not isinstance(key, str):
        raise _fail(
            "signature mapping keys must be strings",
            "signatures",
            "invalid_type",
        )
    if key in {"*", "index", "snapshot", snapshot.digest}:
        return ("index", None)
    if "@" in key:
        name, version = key.split("@", 1)
        if not name or not version:
            raise _fail(
                f"invalid package signature key {key!r}",
                "signatures",
                "invalid_signature_key",
            )
        if not any(
            package.name == name and package.version == version
            for package in snapshot.packages
        ):
            raise _fail(
                f"signature names unknown package {key!r}",
                "signatures",
                "unknown_package",
            )
        return ("package", key)
    raise _fail(
        f"signature key {key!r} must be 'index', 'snapshot', '*' or NAME@VERSION",
        "signatures",
        "invalid_signature_key",
    )


def verify_index(
    snapshot: Snapshot,
    trust_store: TrustStore | None = None,
    signatures: (
        SignatureMetadata
        | Mapping[str, SignatureMetadata]
        | Iterable[SignatureMetadata]
        | None
    ) = None,
    *,
    now: datetime | str | None = None,
    require_all: bool = False,
) -> VerificationResult:
    """Verify an index digest and any detached signatures supplied by callers."""

    try:
        canonical = validate_snapshot(snapshot)
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error

    key_ids: set[str] = set()
    verified_packages: set[str] = set()
    signed = False

    if signatures is None:
        if trust_store is not None:
            store = validate_trust_store(trust_store)
            for package in canonical.packages:
                key_ids.add(
                    store.verify_key(
                        package.source.signature_key_id,
                        now=now,
                    ).key_id
                )
    else:
        if trust_store is None:
            raise VerificationError(
                "a trust store is required to verify signatures",
                path="trust_store",
                code="missing_trust_store",
            )
        store = validate_trust_store(trust_store)
        if isinstance(signatures, SignatureMetadata):
            key = verify_signature(
                canonical_index_payload(canonical),
                signatures,
                store,
                now=now,
            )
            key_ids.add(key.key_id)
            verified_packages.update(
                f"{package.name}@{package.version}"
                for package in canonical.packages
            )
            signed = True
        elif isinstance(signatures, Mapping):
            if not signatures:
                raise MissingSignatureError(
                    "no index signatures were supplied",
                    path="signatures",
                    code="missing_signature",
                )
            for raw_key, signature in sorted(signatures.items()):
                target, package_key = _signature_mapping_key(
                    raw_key,
                    snapshot=canonical,
                )
                if target == "index":
                    key = verify_signature(
                        canonical_index_payload(canonical),
                        signature,
                        store,
                        now=now,
                    )
                    verified_packages.update(
                        f"{package.name}@{package.version}"
                        for package in canonical.packages
                    )
                else:
                    assert package_key is not None
                    name, version = package_key.split("@", 1)
                    record = next(
                        package
                        for package in canonical.packages
                        if package.name == name and package.version == version
                    )
                    key = verify_index_package(
                        record,
                        signature,
                        store,
                        now=now,
                    )
                    verified_packages.add(package_key)
                key_ids.add(key.key_id)
                signed = True
        else:
            if isinstance(signatures, (str, bytes, bytearray)):
                raise _fail(
                    "signatures must contain SignatureMetadata values",
                    "signatures",
                    "invalid_type",
                )
            try:
                values = tuple(signatures)
            except TypeError as error:
                raise _fail(
                    "signatures must be a mapping or iterable",
                    "signatures",
                    "invalid_type",
                ) from error
            if not values:
                raise MissingSignatureError(
                    "no index signatures were supplied",
                    path="signatures",
                    code="missing_signature",
                )
            for signature in values:
                key = verify_signature(
                    canonical_index_payload(canonical),
                    signature,
                    store,
                    now=now,
                )
                key_ids.add(key.key_id)
                verified_packages.update(
                    f"{package.name}@{package.version}"
                    for package in canonical.packages
                )
                signed = True

    if require_all:
        missing = sorted(
            f"{package.name}@{package.version}"
            for package in canonical.packages
            if f"{package.name}@{package.version}" not in verified_packages
        )
        if missing:
            raise MissingSignatureError(
                f"missing package signature for {missing[0]}",
                path="signatures",
                code="missing_signature",
            )

    return VerificationResult(
        kind="index",
        digest=canonical.digest,
        packages=tuple(
            f"{package.name}@{package.version}"
            for package in canonical.packages
        ),
        key_ids=tuple(sorted(key_ids)),
        signed=signed,
    )


def verify_index_digest(snapshot: Snapshot) -> str:
    try:
        canonical = validate_snapshot(snapshot)
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    return canonical.digest


verify_snapshot = verify_index
parse_trust = parse_trust_store
serialize_trust = serialize_trust_store


__all__ = [
    "Ed25519SigningKey",
    "KEY_STATUSES",
    "KeyRing",
    "SignerKey",
    "SigningKey",
    "TRUST_FORMAT",
    "TrustStore",
    "TrustStoreModel",
    "TrustedKey",
    "VerificationResult",
    "coerce_now",
    "dump_trust_store",
    "ed25519_public_key",
    "ed25519_sign",
    "ed25519_verify",
    "format_timestamp",
    "load_signing_key",
    "load_trust_store",
    "normalize_timestamp",
    "parse_timestamp",
    "parse_trust_store",
    "parse_trust",
    "serialize_trust_store",
    "serialize_trust",
    "serialize_trust_store_bytes",
    "sign_payload",
    "trust_store_from_mapping",
    "trusted_key_from_mapping",
    "validate_trust_store",
    "validate_trusted_key",
    "verify_index",
    "verify_index_digest",
    "verify_index_package",
    "verify_lockfile",
    "verify_locked_package",
    "verify_signature",
    "verify_snapshot",
]
