"""Immutable values and validation rules for Kova registry index snapshots."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import re
from typing import Any
from urllib.parse import urlsplit

from .canonical import canonical_json_bytes
from .errors import ValidationError
from .semver import SemVer, VersionRequirement


FORMAT = "kova.registry.index/v1"
FORMAT_DESCRIPTION = "Kova sparse registry snapshot"
LEGACY_FORMAT = "kovar.registry.index/v1"
SNAPSHOT_DIGEST_ALGORITHM = "sha256"
MAX_EPOCH = (1 << 63) - 1

_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$", re.ASCII)
_FEATURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$", re.ASCII)
_KEY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,255}$", re.ASCII)
_SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$", re.ASCII)
_GIT_REVISION_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$", re.ASCII)
_BAD_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})", re.ASCII)
_PERCENT_CONTROL_RE = re.compile(r"%(?:0[0-9A-Fa-f]|1[0-9A-Fa-f]|7[Ff])", re.ASCII)
_MAX_URL_LENGTH = 2048
_MAX_YANK_REASON_LENGTH = 1024


def _normalize_format(value: str | None, *, default: str = FORMAT) -> str:
    return value if value in (FORMAT, LEGACY_FORMAT) else default


@dataclass(frozen=True, slots=True)
class Source:
    """The immutable source identity of one published package archive."""

    kind: str
    url: str
    artifact_digest: str
    signature_key_id: str
    revision: str | None = None


@dataclass(frozen=True, slots=True)
class Dependency:
    name: str
    requirement: str
    features: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Dependencies:
    normal: tuple[Dependency, ...] = ()
    dev: tuple[Dependency, ...] = ()
    build: tuple[Dependency, ...] = ()


@dataclass(frozen=True, slots=True)
class PackageRecord:
    name: str
    version: str
    source: Source
    dependencies: Dependencies = Dependencies()
    yanked: bool = False
    yanked_reason: str | None = None

    # Wire identity retained for byte-stable round-trips of legacy documents.
    source_format: str = field(default=FORMAT, kw_only=True, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A fully materialized registry snapshot.

    ``digest`` is derived from the canonical body rather than stored, so a
    snapshot can never expose stale digest metadata.
    """

    epoch: int
    packages: tuple[PackageRecord, ...]

    # Parsed legacy inputs retain their wire format so an unchanged document
    # re-serializes byte-for-byte. New values use the canonical Kova identity.
    source_format: str | None = field(
        default=None,
        kw_only=True,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if self.source_format is not None:
            return
        packages = self.packages
        if not isinstance(packages, (tuple, list)):
            object.__setattr__(self, "source_format", FORMAT)
            return
        formats = {
            record.source_format if isinstance(record, PackageRecord) else None
            for record in packages
        }
        inferred = (
            LEGACY_FORMAT
            if packages and formats == {LEGACY_FORMAT}
            else FORMAT
        )
        object.__setattr__(self, "source_format", inferred)

    @property
    def format(self) -> str:
        return FORMAT

    @property
    def digest(self) -> str:
        return snapshot_digest(self)

    def body(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "format": _normalize_format(self.source_format),
            "packages": [package_to_mapping(record) for record in self.packages],
        }

    def to_mapping(self) -> dict[str, Any]:
        body = self.body()
        body["digest"] = self.digest
        return body


def _fail(message: str, path: str, code: str) -> ValidationError:
    return ValidationError(message, path=path, code=code)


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
        code = "missing_digest" if any("digest" in key for key in missing) else "missing_field"
        raise _fail(f"missing required field {missing[0]!r}", path, code)
    unknown = sorted(present - required_set - optional_set)
    if unknown:
        raise _fail(f"unknown field {unknown[0]!r}", path, "unknown_field")


def _string(value: Any, path: str, code: str = "invalid_type") -> str:
    if not isinstance(value, str):
        raise _fail("expected a string", path, code)
    return value


def _boolean(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise _fail("expected a boolean", path, "invalid_type")
    return value


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise _fail("expected an array", path, "invalid_type")
    return value


def _collection(value: Any, path: str, noun: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Iterable):
        raise _fail(f"expected a collection of {noun}", path, "invalid_type")
    try:
        return tuple(value)
    except TypeError as error:
        raise _fail(f"expected a collection of {noun}", path, "invalid_type") from error


def validate_package_name(name: str, *, path: str = "name") -> str:
    _string(name, path, "invalid_package_name")
    if name == "_" or _PACKAGE_NAME_RE.fullmatch(name) is None:
        raise _fail(
            "package names must match [A-Za-z_][A-Za-z0-9_]{0,127}, excluding '_'",
            path,
            "invalid_package_name",
        )
    return name


def validate_feature_name(feature: str, *, path: str = "feature") -> str:
    _string(feature, path, "invalid_feature")
    if _FEATURE_RE.fullmatch(feature) is None:
        raise _fail(
            "feature names must match [A-Za-z0-9][A-Za-z0-9._+-]{0,127}",
            path,
            "invalid_feature",
        )
    return feature


def normalize_sha256(digest: str, *, path: str = "artifact_digest") -> str:
    _string(digest, path, "invalid_digest")
    match = _SHA256_RE.fullmatch(digest)
    if match is None:
        raise _fail(
            "digest must be 'sha256:' followed by exactly 64 hexadecimal characters",
            path,
            "invalid_digest",
        )
    return "sha256:" + match.group(1).lower()


def validate_epoch(epoch: int, *, path: str = "epoch") -> int:
    if type(epoch) is not int or not 0 <= epoch <= MAX_EPOCH:
        raise _fail(
            f"epoch must be an integer in [0, {MAX_EPOCH}]",
            path,
            "invalid_epoch",
        )
    return epoch


def validate_yanked(
    yanked: bool,
    reason: str | None,
    *,
    path: str = "yanked",
) -> tuple[bool, str | None]:
    _boolean(yanked, path)
    if not yanked:
        if reason is not None:
            raise _fail(
                "yanked_reason is only allowed when yanked is true",
                path + "_reason",
                "invalid_yank_metadata",
            )
        return False, None
    if not isinstance(reason, str):
        raise _fail(
            "a yanked package requires a non-empty yanked_reason",
            path + "_reason",
            "invalid_yank_metadata",
        )
    if not reason or len(reason) > _MAX_YANK_REASON_LENGTH:
        raise _fail(
            f"yanked_reason must contain 1-{_MAX_YANK_REASON_LENGTH} characters",
            path + "_reason",
            "invalid_yank_metadata",
        )
    if reason != reason.strip():
        raise _fail(
            "yanked_reason must not have leading or trailing whitespace",
            path + "_reason",
            "invalid_yank_metadata",
        )
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in reason):
        raise _fail(
            "yanked_reason must not contain control characters",
            path + "_reason",
            "invalid_yank_metadata",
        )
    try:
        reason.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _fail(
            "yanked_reason must contain Unicode scalar values",
            path + "_reason",
            "invalid_unicode",
        ) from error
    return True, reason


def validate_source(source: Source, *, path: str = "source") -> Source:
    if not isinstance(source, Source):
        raise _fail("expected a Source value", path, "invalid_type")
    if source.kind not in {"git", "tarball"}:
        raise _fail("source kind must be 'git' or 'tarball'", path + ".kind", "invalid_source")
    url = _string(source.url, path + ".url", "invalid_source")
    if len(url) > _MAX_URL_LENGTH or any(ord(character) < 0x21 or ord(character) > 0x7E for character in url):
        raise _fail(
            "source URL must be printable ASCII without whitespace",
            path + ".url",
            "invalid_source",
        )
    if "\\" in url:
        raise _fail(
            "source URL must not contain backslashes",
            path + ".url",
            "invalid_source",
        )
    if "?" in url or "#" in url:
        raise _fail(
            "source URL must not contain query or fragment delimiters",
            path + ".url",
            "invalid_source",
        )
    if _BAD_PERCENT_ESCAPE_RE.search(url):
        raise _fail(
            "source URL contains an invalid percent escape",
            path + ".url",
            "invalid_source",
        )
    if _PERCENT_CONTROL_RE.search(url):
        raise _fail(
            "source URL contains a percent-encoded control character",
            path + ".url",
            "invalid_source",
        )
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        parsed.port
    except ValueError as error:
        raise _fail(
            f"source URL is malformed: {error}",
            path + ".url",
            "invalid_source",
        ) from error
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path
    ):
        raise _fail(
            "source URL must be a credential-free HTTPS URL without query or fragment",
            path + ".url",
            "invalid_source",
        )

    digest = normalize_sha256(source.artifact_digest, path=path + ".artifact_digest")
    key_id = _string(source.signature_key_id, path + ".signature_key_id", "invalid_signature_key_id")
    if _KEY_ID_RE.fullmatch(key_id) is None:
        raise _fail(
            "signature_key_id must match [A-Za-z0-9][A-Za-z0-9._:+/-]{0,255}",
            path + ".signature_key_id",
            "invalid_signature_key_id",
        )
    if source.kind == "git":
        revision = _string(source.revision, path + ".revision", "invalid_source")
        if _GIT_REVISION_RE.fullmatch(revision) is None:
            raise _fail(
                "Git sources require a full lowercase 40- or 64-character revision",
                path + ".revision",
                "invalid_source",
            )
        normalized_revision: str | None = revision
    else:
        if source.revision is not None:
            raise _fail(
                "tarball sources must not carry a Git revision",
                path + ".revision",
                "invalid_source",
            )
        normalized_revision = None
    return Source(
        kind=source.kind,
        url=url,
        artifact_digest=digest,
        signature_key_id=key_id,
        revision=normalized_revision,
    )


def validate_dependency(
    dependency: Dependency,
    *,
    path: str = "dependency",
    owner: str | None = None,
) -> Dependency:
    name = validate_package_name(dependency.name, path=path + ".name")
    if owner is not None and name == owner:
        raise _fail(
            "a package cannot depend on itself",
            path + ".name",
            "self_dependency",
        )
    requirement = VersionRequirement.parse(
        dependency.requirement,
        path=path + ".requirement",
    ).text
    features: list[str] = []
    seen: set[str] = set()
    values = _collection(dependency.features, path + ".features", "features")
    for index, feature in enumerate(values):
        feature_path = f"{path}.features[{index}]"
        value = validate_feature_name(feature, path=feature_path)
        if value in seen:
            raise _fail(
                f"duplicate feature {value!r}",
                feature_path,
                "duplicate_feature",
            )
        seen.add(value)
        features.append(value)
    features.sort()
    return Dependency(name=name, requirement=requirement, features=tuple(features))


def validate_dependencies(
    dependencies: Dependencies,
    *,
    path: str = "dependencies",
    owner: str | None = None,
) -> Dependencies:
    if not isinstance(dependencies, Dependencies):
        raise _fail("expected a Dependencies value", path, "invalid_type")
    groups: dict[str, tuple[Dependency, ...]] = {}
    for kind in ("normal", "dev", "build"):
        values = _collection(
            getattr(dependencies, kind),
            f"{path}.{kind}",
            f"{kind} dependencies",
        )
        validated: list[Dependency] = []
        seen_names: set[str] = set()
        for index, dependency in enumerate(values):
            if not isinstance(dependency, Dependency):
                raise _fail(
                    "expected a Dependency value",
                    f"{path}.{kind}[{index}]",
                    "invalid_type",
                )
            item = validate_dependency(
                dependency,
                path=f"{path}.{kind}[{index}]",
                owner=owner,
            )
            if item.name in seen_names:
                raise _fail(
                    f"duplicate {kind} dependency on {item.name!r}",
                    f"{path}.{kind}[{index}].name",
                    "duplicate_dependency",
                )
            seen_names.add(item.name)
            validated.append(item)
        validated.sort(key=lambda item: (item.name, item.requirement, item.features))
        groups[kind] = tuple(validated)
    return Dependencies(normal=groups["normal"], dev=groups["dev"], build=groups["build"])


def validate_package(record: PackageRecord, *, path: str = "package") -> PackageRecord:
    if not isinstance(record, PackageRecord):
        raise _fail("expected a PackageRecord value", path, "invalid_type")
    name = validate_package_name(record.name, path=path + ".name")
    version = str(SemVer.parse(record.version, path=path + ".version"))
    source = validate_source(record.source, path=path + ".source")
    dependencies = validate_dependencies(
        record.dependencies,
        path=path + ".dependencies",
        owner=name,
    )
    yanked, reason = validate_yanked(
        record.yanked,
        record.yanked_reason,
        path=path + ".yanked",
    )
    return PackageRecord(
        name=name,
        version=version,
        source=source,
        dependencies=dependencies,
        yanked=yanked,
        yanked_reason=reason,
        source_format=_normalize_format(record.source_format),
    )


def validate_snapshot(snapshot: Snapshot, *, path: str = "snapshot") -> Snapshot:
    if not isinstance(snapshot, Snapshot):
        raise _fail("expected a Snapshot value", path, "invalid_type")
    epoch = validate_epoch(snapshot.epoch, path=path + ".epoch")
    packages: list[PackageRecord] = []
    versions: set[tuple[str, str]] = set()
    values = _collection(snapshot.packages, path + ".packages", "package records")
    for index, record in enumerate(values):
        item = validate_package(record, path=f"{path}.packages[{index}]")
        key = (item.name, item.version)
        if key in versions:
            raise _fail(
                f"duplicate published version {item.name}@{item.version}",
                f"{path}.packages[{index}].version",
                "duplicate_version",
            )
        versions.add(key)
        packages.append(item)
    packages.sort(key=lambda item: (item.name, SemVer.parse(item.version).sort_key))
    source_format = _normalize_format(snapshot.source_format)
    return Snapshot(
        epoch=epoch,
        packages=tuple(packages),
        source_format=source_format,
    )


def canonicalize_snapshot(snapshot: Snapshot) -> Snapshot:
    return validate_snapshot(snapshot)


def source_to_mapping(source: Source) -> dict[str, Any]:
    result: dict[str, Any] = {
        "artifact_digest": source.artifact_digest,
        "kind": source.kind,
        "signature_key_id": source.signature_key_id,
        "url": source.url,
    }
    if source.revision is not None:
        result["revision"] = source.revision
    return result


def dependency_to_mapping(dependency: Dependency) -> dict[str, Any]:
    return {
        "features": list(dependency.features),
        "name": dependency.name,
        "requirement": dependency.requirement,
    }


def dependencies_to_mapping(dependencies: Dependencies) -> dict[str, Any]:
    return {
        "build": [dependency_to_mapping(item) for item in dependencies.build],
        "dev": [dependency_to_mapping(item) for item in dependencies.dev],
        "normal": [dependency_to_mapping(item) for item in dependencies.normal],
    }


def package_to_mapping(record: PackageRecord) -> dict[str, Any]:
    result: dict[str, Any] = {
        "dependencies": dependencies_to_mapping(record.dependencies),
        "name": record.name,
        "source": source_to_mapping(record.source),
        "version": record.version,
        "yanked": record.yanked,
    }
    if record.yanked_reason is not None:
        result["yanked_reason"] = record.yanked_reason
    return result


def snapshot_digest(snapshot: Snapshot) -> str:
    canonical = validate_snapshot(snapshot)
    payload = canonical_json_bytes(canonical.body())
    return f"{SNAPSHOT_DIGEST_ALGORITHM}:{hashlib.sha256(payload).hexdigest()}"


def source_from_mapping(value: Any, *, path: str = "source") -> Source:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("artifact_digest", "kind", "signature_key_id", "url"),
        optional=("revision",),
        path=path,
    )
    source = Source(
        kind=_string(obj["kind"], path + ".kind", "invalid_source"),
        url=_string(obj["url"], path + ".url", "invalid_source"),
        artifact_digest=_string(
            obj["artifact_digest"],
            path + ".artifact_digest",
            "invalid_digest",
        ),
        signature_key_id=_string(
            obj["signature_key_id"],
            path + ".signature_key_id",
            "invalid_signature_key_id",
        ),
        revision=(
            _string(obj["revision"], path + ".revision", "invalid_source")
            if "revision" in obj
            else None
        ),
    )
    return validate_source(source, path=path)


def dependency_from_mapping(value: Any, *, path: str = "dependency") -> Dependency:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("name", "requirement"),
        optional=("features",),
        path=path,
    )
    features_value = obj.get("features", [])
    features = _list(features_value, path + ".features")
    dependency = Dependency(
        name=_string(obj["name"], path + ".name", "invalid_package_name"),
        requirement=_string(
            obj["requirement"],
            path + ".requirement",
            "invalid_version_requirement",
        ),
        features=tuple(
            _string(feature, f"{path}.features[{index}]", "invalid_feature")
            for index, feature in enumerate(features)
        ),
    )
    return validate_dependency(dependency, path=path)


def dependencies_from_mapping(value: Any, *, path: str = "dependencies") -> Dependencies:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=(),
        optional=("normal", "dev", "build"),
        path=path,
    )
    groups: dict[str, tuple[Dependency, ...]] = {}
    for kind in ("normal", "dev", "build"):
        values = _list(obj.get(kind, []), f"{path}.{kind}")
        groups[kind] = tuple(
            dependency_from_mapping(item, path=f"{path}.{kind}[{index}]")
            for index, item in enumerate(values)
        )
    return Dependencies(normal=groups["normal"], dev=groups["dev"], build=groups["build"])


def package_from_mapping(
    value: Any,
    *,
    path: str = "package",
    source_format: str = FORMAT,
) -> PackageRecord:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("name", "source", "version", "yanked"),
        optional=("dependencies", "yanked_reason"),
        path=path,
    )
    dependencies = (
        dependencies_from_mapping(obj["dependencies"], path=path + ".dependencies")
        if "dependencies" in obj
        else Dependencies()
    )
    reason_value = (
        _string(obj["yanked_reason"], path + ".yanked_reason", "invalid_yank_metadata")
        if "yanked_reason" in obj
        else None
    )
    record = PackageRecord(
        name=_string(obj["name"], path + ".name", "invalid_package_name"),
        version=_string(obj["version"], path + ".version", "invalid_semver"),
        source=source_from_mapping(obj["source"], path=path + ".source"),
        dependencies=dependencies,
        yanked=_boolean(obj["yanked"], path + ".yanked"),
        yanked_reason=reason_value,
        source_format=_normalize_format(source_format),
    )
    return validate_package(record, path=path)


def snapshot_from_mapping(
    value: Any,
    *,
    path: str = "snapshot",
    verify_digest: bool = True,
) -> Snapshot:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("digest", "epoch", "format", "packages"),
        path=path,
    )
    declared_format = _string(obj["format"], path + ".format", "invalid_format")
    if declared_format not in (FORMAT, LEGACY_FORMAT):
        raise _fail(
            f"unsupported index format {declared_format!r}; expected {FORMAT!r}",
            path + ".format",
            "invalid_format",
        )
    epoch = validate_epoch(obj["epoch"], path=path + ".epoch")
    packages = _list(obj["packages"], path + ".packages")
    snapshot = Snapshot(
        epoch=epoch,
        packages=tuple(
            package_from_mapping(
                item,
                path=f"{path}.packages[{index}]",
                source_format=declared_format,
            )
            for index, item in enumerate(packages)
        ),
        source_format=declared_format,
    )
    canonical = validate_snapshot(snapshot, path=path)
    if verify_digest:
        declared_digest = _string(obj["digest"], path + ".digest", "invalid_digest")
        normalized_digest = normalize_sha256(declared_digest, path=path + ".digest")
        actual_digest = snapshot_digest(canonical)
        if normalized_digest != actual_digest:
            raise _fail(
                f"declared digest {normalized_digest} does not match {actual_digest}",
                path + ".digest",
                "digest_mismatch",
            )
    return canonical
