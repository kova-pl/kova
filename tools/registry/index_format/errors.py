"""Errors raised by the Kovar registry index format tooling."""

from __future__ import annotations


class IndexFormatError(ValueError):
    """Base class for every parse, validation, or digest failure."""

    code = "index_format_error"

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

    def at(self, prefix: str) -> "IndexFormatError":
        """Return the same failure with a more specific location."""
        path = f"{prefix}.{self.path}" if self.path else prefix
        return type(self)(self.message, path=path, code=self.code)


class JSONParseError(IndexFormatError):
    """The input is not strict UTF-8 JSON."""

    code = "malformed_json"


class DuplicateKeyError(JSONParseError):
    """A JSON object repeats a member name."""

    code = "duplicate_key"


class ValidationError(IndexFormatError):
    """A decoded value violates the index snapshot schema."""

    code = "invalid"


class DigestMismatchError(ValidationError):
    """The snapshot digest does not cover the canonical snapshot body."""

    code = "digest_mismatch"
