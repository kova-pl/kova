"""Kova package registry index format.

The package exposes strict parsing, deterministic serialization, validation,
and a small command-line front end for ``kova.registry.index/v1`` snapshots.
Legacy ``kovar.registry.index/v1`` documents are accepted and retain their
wire identity when round-tripped.
"""

from __future__ import annotations

from .canonical import canonical_json, canonical_json_bytes, strict_json_loads
from .codec import (
    canonicalize,
    parse_auto,
    parse_ndjson,
    parse_snapshot,
    serialize_ndjson,
    serialize_ndjson_bytes,
    serialize_snapshot,
    serialize_snapshot_bytes,
    validate,
)
from .errors import (
    DigestMismatchError,
    DuplicateKeyError,
    IndexFormatError,
    JSONParseError,
    ValidationError,
)
from .model import (
    FORMAT,
    LEGACY_FORMAT,
    SNAPSHOT_DIGEST_ALGORITHM,
    Dependencies,
    Dependency,
    PackageRecord,
    Snapshot,
    Source,
    canonicalize_snapshot,
    normalize_sha256,
    package_from_mapping,
    package_to_mapping,
    snapshot_digest,
    snapshot_from_mapping,
    source_from_mapping,
    validate_dependencies,
    validate_dependency,
    validate_epoch,
    validate_feature_name,
    validate_package,
    validate_package_name,
    validate_snapshot,
    validate_source,
    validate_yanked,
)
from .semver import SemVer, VersionRequirement, version_sort_key


__all__ = [
    "FORMAT",
    "LEGACY_FORMAT",
    "SNAPSHOT_DIGEST_ALGORITHM",
    "Dependencies",
    "Dependency",
    "DigestMismatchError",
    "DuplicateKeyError",
    "IndexFormatError",
    "JSONParseError",
    "PackageRecord",
    "SemVer",
    "Snapshot",
    "Source",
    "ValidationError",
    "VersionRequirement",
    "canonical_json",
    "canonical_json_bytes",
    "canonicalize",
    "canonicalize_snapshot",
    "normalize_sha256",
    "package_from_mapping",
    "package_to_mapping",
    "parse_auto",
    "parse_ndjson",
    "parse_snapshot",
    "serialize_ndjson",
    "serialize_ndjson_bytes",
    "serialize_snapshot",
    "serialize_snapshot_bytes",
    "snapshot_digest",
    "snapshot_from_mapping",
    "source_from_mapping",
    "strict_json_loads",
    "validate",
    "validate_dependencies",
    "validate_dependency",
    "validate_epoch",
    "validate_feature_name",
    "validate_package",
    "validate_package_name",
    "validate_snapshot",
    "validate_source",
    "validate_yanked",
    "version_sort_key",
]
