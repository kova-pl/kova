"""Stable failures raised by the Kovar registry lock and trust tooling."""

from __future__ import annotations


class LockTrustError(ValueError):
    """Base class for every lockfile, trust, cache, and replay failure."""

    code = "lock_trust_error"

    def __init__(
        self,
        message: str,
        *,
        path: str = "$",
        code: str | None = None,
    ) -> None:
        self.message = message
        self.path = path
        self.code = code or self.code
        location = f"{path}: " if path else ""
        super().__init__(location + message)

    def at(self, prefix: str) -> "LockTrustError":
        path = f"{prefix}.{self.path}" if self.path else prefix
        return type(self)(self.message, path=path, code=self.code)


class JSONParseError(LockTrustError):
    """The input is not strict UTF-8 JSON, or does not match the expected shape."""

    code = "malformed_json"


class DuplicateKeyError(JSONParseError):
    """A JSON object repeats a member name."""

    code = "duplicate_key"


class ValidationError(LockTrustError):
    """A decoded lockfile or trust value violates the schema."""

    code = "invalid"


class DigestMismatchError(ValidationError):
    """A canonical document digest does not cover its body."""

    code = "digest_mismatch"


class VerificationError(LockTrustError):
    """A signature or trust decision failed closed."""

    code = "verification_failed"


class UnknownKeyError(VerificationError):
    """The signature names a key that is absent from the trust store."""

    code = "unknown_key"


class RevokedKeyError(VerificationError):
    """The signature names a revoked signer key."""

    code = "revoked_key"


class ExpiredKeyError(VerificationError):
    """The signature names an expired signer key."""

    code = "expired_key"


class SignatureMismatchError(VerificationError):
    """A signature is malformed or does not match the canonical payload."""

    code = "signature_mismatch"


class MissingSignatureError(VerificationError):
    """Required signature metadata is absent."""

    code = "missing_signature"


class MissingKeyError(VerificationError):
    """A required key or trust-store record is absent."""

    code = "missing_key"


class CacheError(LockTrustError):
    """Base class for content-addressed cache failures."""

    code = "cache_error"


class CacheMissingError(CacheError):
    """A requested artifact is absent from the local cache."""

    code = "cache_missing"


class CacheCorruptError(CacheError):
    """A cache object's bytes do not match its content address."""

    code = "cache_corrupt"


class ArtifactDigestMismatchError(CacheError):
    """Fetched or staged bytes do not match the lockfile digest."""

    code = "artifact_digest_mismatch"


class ReplayError(ValidationError):
    """An offline replay cannot proceed without violating the lock contract."""

    code = "replay_error"


class LockBuildError(ValidationError):
    """A lockfile cannot be derived from an index and resolution."""

    code = "lock_build_error"


# Purpose-oriented aliases for downstream callers.
LockfileError = LockTrustError
TrustStoreError = LockTrustError
SignatureError = VerificationError
UnknownSignerError = UnknownKeyError
CacheIntegrityError = CacheError


__all__ = [
    "ArtifactDigestMismatchError",
    "CacheCorruptError",
    "CacheError",
    "CacheIntegrityError",
    "CacheMissingError",
    "DigestMismatchError",
    "DuplicateKeyError",
    "ExpiredKeyError",
    "JSONParseError",
    "LockBuildError",
    "LockTrustError",
    "LockfileError",
    "MissingKeyError",
    "MissingSignatureError",
    "ReplayError",
    "RevokedKeyError",
    "SignatureError",
    "SignatureMismatchError",
    "TrustStoreError",
    "UnknownKeyError",
    "UnknownSignerError",
    "ValidationError",
    "VerificationError",
]
