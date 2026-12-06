"""Canonical lockfile values and signed package identity payloads."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
import re
from typing import Any

from ..index_format import (
    PackageRecord,
    SemVer,
    Snapshot,
    Source,
    normalize_sha256,
    package_to_mapping,
    source_from_mapping,
    validate_package_name,
    validate_package,
    validate_snapshot,
    validate_source,
)
from ..index_format.errors import IndexFormatError
from ..index_format.model import source_to_mapping
from .canonical import (
    canonical_json,
    canonical_json_bytes,
    encode_base64url,
    merge_input,
    normalize_binary_text,
    sha256_bytes,
    strict_json_loads,
)
from .errors import (
    DigestMismatchError,
    JSONParseError,
    LockTrustError,
    ValidationError,
)


FORMAT = "kova.registry.lock/v1"
LOCK_FORMAT = FORMAT
PACKAGE_PAYLOAD_FORMAT = "kova.registry.lock.package/v1"
INDEX_PACKAGE_PAYLOAD_FORMAT = "kova.registry.index.package/v1"
SUPPORTED_SIGNATURE_ALGORITHMS = ("ed25519",)

_LEGACY_FORMAT = "kovar.registry.lock/v1"
_LEGACY_PACKAGE_PAYLOAD_FORMAT = "kovar.registry.lock.package/v1"
_LEGACY_INDEX_PACKAGE_PAYLOAD_FORMAT = "kovar.registry.index.package/v1"

_KEY_ID_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,255}$",
    re.ASCII,
)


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


def _wrap_index_error(error: IndexFormatError) -> ValidationError:
    return ValidationError(
        error.message,
        path=error.path,
        code=error.code,
    )


def validate_key_id(key_id: str, *, path: str = "key_id") -> str:
    _string(key_id, path, "invalid_signature_key_id")
    if _KEY_ID_RE.fullmatch(key_id) is None:
        raise _fail(
            "signature key ID must match [A-Za-z0-9][A-Za-z0-9._:+/-]{0,255}",
            path,
            "invalid_signature_key_id",
        )
    return key_id


@dataclass(frozen=True, slots=True)
class SignatureMetadata:
    """A detached Ed25519 signature and the stable signer identity."""

    algorithm: str
    key_id: str
    value: str
    # Preserve the domain when callers reconstruct a package from its fields.
    _legacy_lock_payload: bool = field(default=False, kw_only=True, repr=False)

    def to_mapping(self) -> dict[str, str]:
        value = (
            encode_base64url(self.value)
            if isinstance(self.value, (bytes, bytearray, memoryview))
            else self.value
        )
        return {
            "algorithm": self.algorithm,
            "key_id": self.key_id,
            "value": value,
        }

    def verify(
        self,
        payload: Any,
        trust_store: Any,
        *,
        now: Any = None,
    ) -> Any:
        from .trust import verify_signature

        return verify_signature(
            payload,
            self,
            trust_store,
            now=now,
        )


def validate_signature_metadata(
    signature: SignatureMetadata,
    *,
    path: str = "signature",
) -> SignatureMetadata:
    if not isinstance(signature, SignatureMetadata):
        raise _fail("expected a SignatureMetadata value", path, "invalid_type")
    algorithm = _string(
        signature.algorithm,
        path + ".algorithm",
        "invalid_signature_algorithm",
    )
    if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
        raise _fail(
            f"unsupported signature algorithm {algorithm!r}",
            path + ".algorithm",
            "invalid_signature_algorithm",
        )
    key_id = validate_key_id(signature.key_id, path=path + ".key_id")
    if isinstance(signature.value, (bytes, bytearray, memoryview)):
        raw_value = bytes(signature.value)
        if len(raw_value) != 64:
            raise _fail(
                "expected exactly 64 decoded signature bytes",
                path + ".value",
                "invalid_signature",
            )
        value = encode_base64url(raw_value)
    else:
        try:
            value = normalize_binary_text(
                signature.value,
                length=64,
                path=path + ".value",
                code="invalid_signature",
            )
        except ValidationError:
            raise
    return SignatureMetadata(
        algorithm=algorithm,
        key_id=key_id,
        value=value,
        _legacy_lock_payload=signature._legacy_lock_payload,
    )


def signature_from_mapping(
    value: Any,
    *,
    path: str = "signature",
) -> SignatureMetadata:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("algorithm", "key_id", "value"),
        path=path,
    )
    return validate_signature_metadata(
        SignatureMetadata(
            algorithm=_string(
                obj["algorithm"],
                path + ".algorithm",
                "invalid_signature_algorithm",
            ),
            key_id=_string(
                obj["key_id"],
                path + ".key_id",
                "invalid_signature_key_id",
            ),
            value=_string(obj["value"], path + ".value", "invalid_signature"),
        ),
        path=path,
    )


@dataclass(frozen=True, slots=True)
class DependencyEdge:
    """A locked transitive edge to one exact package version."""

    name: str
    version: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.name, self.version)

    def to_mapping(self) -> dict[str, str]:
        return {"name": self.name, "version": self.version}


LockedDependency = DependencyEdge


def validate_dependency_edge(
    edge: DependencyEdge,
    *,
    path: str = "dependency",
    owner: str | None = None,
) -> DependencyEdge:
    if not isinstance(edge, DependencyEdge):
        raise _fail("expected a DependencyEdge value", path, "invalid_type")
    try:
        name = validate_package_name(edge.name, path=path + ".name")
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    if owner is not None and name == owner:
        raise _fail(
            "a locked package cannot depend on itself",
            path + ".name",
            "self_dependency",
        )
    try:
        version = str(SemVer.parse(edge.version, path=path + ".version"))
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    return DependencyEdge(name=name, version=version)


def dependency_edge_from_mapping(
    value: Any,
    *,
    path: str = "dependency",
    owner: str | None = None,
) -> DependencyEdge:
    obj = _object(value, path)
    _exact_fields(obj, required=("name", "version"), path=path)
    return validate_dependency_edge(
        DependencyEdge(
            name=_string(obj["name"], path + ".name", "invalid_package_name"),
            version=_string(obj["version"], path + ".version", "invalid_semver"),
        ),
        path=path,
        owner=owner,
    )


@dataclass(frozen=True, slots=True)
class LockedPackage:
    """One immutable package identity in a signed lockfile."""

    name: str
    version: str
    source: Source
    dependencies: tuple[DependencyEdge, ...] = ()
    signature: SignatureMetadata | None = None
    _legacy_payload: bool | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        if self._legacy_payload is None:
            signature = self.signature
            object.__setattr__(
                self,
                "_legacy_payload",
                isinstance(signature, SignatureMetadata)
                and signature._legacy_lock_payload,
            )

    @property
    def artifact_digest(self) -> str:
        return self.source.artifact_digest

    @property
    def signature_key_id(self) -> str:
        return self.source.signature_key_id

    @property
    def key(self) -> tuple[str, str]:
        return (self.name, self.version)

    def _uses_legacy_payload(self) -> bool:
        return self._legacy_payload is True

    def payload(self) -> dict[str, Any]:
        """Return the canonical, signature-excluded package identity."""

        dependencies = sorted(
            self.dependencies,
            key=lambda item: (
                item.name,
                SemVer.parse(item.version).sort_key,
            ),
        )
        return {
            "dependencies": [
                dependency.to_mapping()
                for dependency in dependencies
            ],
            "format": (
                _LEGACY_PACKAGE_PAYLOAD_FORMAT
                if self._uses_legacy_payload()
                else PACKAGE_PAYLOAD_FORMAT
            ),
            "name": self.name,
            "source": source_to_mapping(self.source),
            "version": self.version,
        }

    def payload_bytes(self) -> bytes:
        return canonical_json_bytes(self.payload())

    def to_mapping(self) -> dict[str, Any]:
        dependencies = sorted(
            self.dependencies,
            key=lambda item: (
                item.name,
                SemVer.parse(item.version).sort_key,
            ),
        )
        result: dict[str, Any] = {
            "dependencies": [
                dependency.to_mapping()
                for dependency in dependencies
            ],
            "name": self.name,
            "source": source_to_mapping(self.source),
            "version": self.version,
        }
        if self.signature is not None:
            result["signature"] = self.signature.to_mapping()
        return result

    def verify(self, trust_store: Any, *, now: Any = None) -> Any:
        from .trust import verify_locked_package

        return verify_locked_package(self, trust_store, now=now)


LockEntry = LockedPackage


def validate_locked_package(
    package: LockedPackage,
    *,
    path: str = "package",
    require_signature: bool = True,
) -> LockedPackage:
    if not isinstance(package, LockedPackage):
        raise _fail("expected a LockedPackage value", path, "invalid_type")
    try:
        name = validate_package_name(package.name, path=path + ".name")
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    try:
        version = str(SemVer.parse(package.version, path=path + ".version"))
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    try:
        source = validate_source(package.source, path=path + ".source")
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error

    signature: SignatureMetadata | None
    if package.signature is None:
        if require_signature:
            raise _fail(
                "a canonical lock entry requires signature metadata",
                path + ".signature",
                "missing_signature",
            )
        signature = None
    else:
        signature = validate_signature_metadata(
            package.signature,
            path=path + ".signature",
        )
        if signature.key_id != source.signature_key_id:
            raise _fail(
                "signature key ID must match source.signature_key_id",
                path + ".signature.key_id",
                "signer_mismatch",
            )

    values = _collection(
        package.dependencies,
        path + ".dependencies",
        "dependency edges",
    )
    dependencies: list[DependencyEdge] = []
    seen: set[str] = set()
    for index, edge in enumerate(values):
        item = validate_dependency_edge(
            edge,
            path=f"{path}.dependencies[{index}]",
            owner=name,
        )
        if item.name in seen:
            raise _fail(
                f"duplicate locked dependency on {item.name!r}",
                f"{path}.dependencies[{index}].name",
                "duplicate_dependency",
            )
        seen.add(item.name)
        dependencies.append(item)
    dependencies.sort(
        key=lambda item: (
            item.name,
            SemVer.parse(item.version).sort_key,
        )
    )
    return LockedPackage(
        name=name,
        version=version,
        source=source,
        dependencies=tuple(dependencies),
        signature=signature,
        _legacy_payload=package._legacy_payload,
    )


def locked_package_from_mapping(
    value: Any,
    *,
    path: str = "package",
    require_signature: bool = True,
) -> LockedPackage:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("name", "source", "version"),
        optional=("dependencies", "signature"),
        path=path,
    )
    if require_signature and "signature" not in obj:
        raise _fail(
            "a canonical lock entry requires signature metadata",
            path + ".signature",
            "missing_signature",
        )
    try:
        source = source_from_mapping(obj["source"], path=path + ".source")
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    dependencies_value = _list(
        obj.get("dependencies", []),
        path + ".dependencies",
    )
    dependencies = tuple(
        dependency_edge_from_mapping(
            item,
            path=f"{path}.dependencies[{index}]",
            owner=_string(obj["name"], path + ".name", "invalid_package_name"),
        )
        for index, item in enumerate(dependencies_value)
    )
    signature = (
        signature_from_mapping(obj["signature"], path=path + ".signature")
        if "signature" in obj
        else None
    )
    return validate_locked_package(
        LockedPackage(
            name=_string(obj["name"], path + ".name", "invalid_package_name"),
            version=_string(obj["version"], path + ".version", "invalid_semver"),
            source=source,
            dependencies=dependencies,
            signature=signature,
        ),
        path=path,
        require_signature=require_signature,
    )


@dataclass(frozen=True, slots=True)
class Lockfile:
    """A complete deterministic lock for one resolved package graph."""

    packages: tuple[LockedPackage, ...]
    index_digest: str | None = None
    _legacy_format: bool | None = field(default=None, kw_only=True, repr=False)
    _invalid_packages: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if isinstance(self.packages, (str, bytes, bytearray)) or not isinstance(
            self.packages, Iterable
        ):
            return
        try:
            packages = tuple(self.packages)
        except TypeError:
            # Validation must reject the collection even if iteration has exhausted it.
            object.__setattr__(self, "_invalid_packages", True)
            return
        object.__setattr__(self, "packages", packages)
        if self._legacy_format is None:
            # Keep the wire format when callers reassemble legacy signed entries.
            object.__setattr__(
                self,
                "_legacy_format",
                bool(packages) and all(
                    isinstance(package, LockedPackage) and package._uses_legacy_payload()
                    for package in packages
                ),
            )

    @property
    def format(self) -> str:
        return _LEGACY_FORMAT if self._legacy_format else FORMAT

    @property
    def digest(self) -> str:
        return lockfile_digest(self)

    def body(self) -> dict[str, Any]:
        canonical = validate_lockfile(self, require_signatures=False)
        return _lockfile_body(
            canonical.packages, canonical.index_digest, canonical.format
        )

    def to_mapping(self) -> dict[str, Any]:
        canonical = validate_lockfile(self, require_signatures=False)
        result = canonical.body()
        result["digest"] = sha256_bytes(canonical_json_bytes(result))
        return result

    def package(self, name: str) -> LockedPackage:
        for package in self.packages:
            if package.name == name:
                return package
        raise KeyError(name)

    @property
    def versions(self) -> dict[str, str]:
        return {
            package.name: package.version
            for package in self.packages
        }

    def __contains__(self, name: object) -> bool:
        return any(package.name == name for package in self.packages)

    @classmethod
    def from_mapping(
        cls,
        value: Any,
        **options: Any,
    ) -> "Lockfile":
        return lockfile_from_mapping(value, **options)

    @classmethod
    def parse(
        cls,
        data: str | bytes | bytearray,
        **options: Any,
    ) -> "Lockfile":
        return parse_lockfile(data, **options)

    @classmethod
    def load(cls, path: str, **options: Any) -> "Lockfile":
        return load_lockfile(path, **options)

    @classmethod
    def from_file(cls, path: str, **options: Any) -> "Lockfile":
        return load_lockfile(path, **options)

    @classmethod
    def from_resolution(
        cls,
        snapshot: Snapshot,
        resolution: object,
        **options: Any,
    ) -> "Lockfile":
        from . import lockfile_from_resolution

        return lockfile_from_resolution(snapshot, resolution, **options)

    def serialize(self, *, require_signatures: bool = True) -> str:
        return serialize_lockfile(
            self,
            require_signatures=require_signatures,
        )

    def dump(
        self,
        path: str,
        *,
        require_signatures: bool = True,
    ) -> None:
        dump_lockfile(
            self,
            path,
            require_signatures=require_signatures,
        )

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())

    def verify(self, trust_store: Any, *, now: Any = None) -> Any:
        from .trust import verify_lockfile

        return verify_lockfile(self, trust_store, now=now)

    def __iter__(self):
        return iter(self.packages)

    def __len__(self) -> int:
        return len(self.packages)


LockFile = Lockfile


def _lockfile_body(
    packages: tuple[LockedPackage, ...],
    index_digest: str | None,
    lock_format: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "format": lock_format,
        "packages": [package.to_mapping() for package in packages],
    }
    if index_digest is not None:
        result["index_digest"] = index_digest
    return result


def _check_dependency_graph(packages: tuple[LockedPackage, ...], *, path: str) -> None:
    by_name = {package.name: package for package in packages}
    edges: dict[str, tuple[str, ...]] = {}
    for index, package in enumerate(packages):
        targets = []
        for dependency in package.dependencies:
            if dependency.name not in by_name:
                raise _fail(
                    f"locked dependency {dependency.name!r} is not present in the lockfile",
                    f"{path}.packages[{index}].dependencies",
                    "missing_lock_target",
                )
            target = by_name[dependency.name]
            if target.version != dependency.version:
                raise _fail(
                    f"locked edge {package.name} -> {dependency.name}@"
                    f"{dependency.version} does not match locked version "
                    f"{target.version}",
                    f"{path}.packages[{index}].dependencies",
                    "dependency_version_mismatch",
                )
            targets.append(dependency.name)
        edges[package.name] = tuple(targets)

    visiting: set[str] = set()
    visited: set[str] = set()
    for root in sorted(edges):
        if root in visited:
            continue
        visiting.add(root)
        stack: list[tuple[str, Iterator[str]]] = [
            (root, iter(edges[root]))
        ]
        while stack:
            name, targets = stack[-1]
            try:
                target = next(targets)
            except StopIteration:
                visiting.remove(name)
                visited.add(name)
                stack.pop()
                continue
            if target in visiting:
                raise _fail(
                    "locked dependency graph contains a cycle",
                    f"{path}.packages",
                    "dependency_cycle",
                )
            if target in visited:
                continue
            visiting.add(target)
            stack.append((target, iter(edges[target])))


def validate_lockfile(
    lockfile: Lockfile,
    *,
    path: str = "lockfile",
    require_signatures: bool = True,
    validate_graph: bool = True,
) -> Lockfile:
    if not isinstance(lockfile, Lockfile):
        raise _fail("expected a Lockfile value", path, "invalid_type")
    index_digest: str | None
    if lockfile.index_digest is None:
        index_digest = None
    else:
        try:
            index_digest = normalize_sha256(
                lockfile.index_digest,
                path=path + ".index_digest",
            )
        except IndexFormatError as error:
            raise _wrap_index_error(error) from error

    if lockfile._invalid_packages:
        raise _fail("expected a collection of locked packages", path + ".packages", "invalid_type")
    values = _collection(lockfile.packages, path + ".packages", "locked packages")
    if require_signatures and not values:
        raise _fail(
            "a signed lockfile must contain at least one package",
            path + ".packages",
            "missing_signature",
        )
    packages: list[LockedPackage] = []
    names: set[str] = set()
    legacy_format = lockfile._legacy_format is True
    for index, package in enumerate(values):
        item = validate_locked_package(
            package,
            path=f"{path}.packages[{index}]",
            require_signature=require_signatures,
        )
        # Use the same signing domain as a reader of the serialized lock.
        signature = item.signature
        if signature is not None and signature._legacy_lock_payload != legacy_format:
            signature = replace(signature, _legacy_lock_payload=legacy_format)
        if item._uses_legacy_payload() != legacy_format or signature is not item.signature:
            item = replace(item, signature=signature, _legacy_payload=legacy_format)
        if item.name in names:
            raise _fail(
                f"duplicate locked package {item.name!r}",
                f"{path}.packages[{index}].name",
                "duplicate_package",
            )
        names.add(item.name)
        packages.append(item)
    packages.sort(
        key=lambda item: (
            item.name,
            SemVer.parse(item.version).sort_key,
        )
    )
    canonical = Lockfile(
        packages=tuple(packages),
        index_digest=index_digest,
        _legacy_format=legacy_format,
    )
    if validate_graph:
        _check_dependency_graph(canonical.packages, path=path)
    return canonical


def lockfile_body(lockfile: Lockfile) -> dict[str, Any]:
    canonical = validate_lockfile(lockfile, require_signatures=False)
    return canonical.body()


def canonical_lock_payload(lockfile: Lockfile) -> bytes:
    """Return the bytes covered by the lockfile digest."""

    return canonical_json_bytes(lockfile_body(lockfile))


def lockfile_digest(lockfile: Lockfile) -> str:
    return sha256_bytes(canonical_lock_payload(lockfile))


def serialize_lockfile(
    lockfile: Lockfile,
    *,
    require_signatures: bool = True,
) -> str:
    """Serialize a canonical lockfile as one-line JSON with a trailing newline."""

    canonical = validate_lockfile(
        lockfile,
        require_signatures=require_signatures,
    )
    body = canonical.body()
    body["digest"] = sha256_bytes(canonical_json_bytes(body))
    return canonical_json_bytes(body).decode("utf-8") + "\n"


def serialize_lockfile_bytes(
    lockfile: Lockfile,
    *,
    require_signatures: bool = True,
) -> bytes:
    return serialize_lockfile(
        lockfile,
        require_signatures=require_signatures,
    ).encode("utf-8")


def lockfile_from_mapping(
    value: Any,
    *,
    path: str = "lockfile",
    verify_digest: bool = True,
    require_signatures: bool = True,
) -> Lockfile:
    obj = _object(value, path)
    _exact_fields(
        obj,
        required=("digest", "format", "packages"),
        optional=("index_digest",),
        path=path,
    )
    declared_format = _string(obj["format"], path + ".format", "invalid_format")
    if declared_format not in (FORMAT, _LEGACY_FORMAT):
        raise _fail(
            f"unsupported lock format {declared_format!r}; expected {FORMAT!r}",
            path + ".format",
            "invalid_format",
        )
    packages_value = _list(obj["packages"], path + ".packages")
    packages = tuple(
        locked_package_from_mapping(
            item,
            path=f"{path}.packages[{index}]",
            require_signature=require_signatures,
        )
        for index, item in enumerate(packages_value)
    )
    index_digest: str | None = None
    if "index_digest" in obj:
        index_digest = _string(
            obj["index_digest"],
            path + ".index_digest",
            "invalid_digest",
        )
    lockfile = validate_lockfile(
        Lockfile(
            packages=packages,
            index_digest=index_digest,
            _legacy_format=declared_format == _LEGACY_FORMAT,
        ),
        path=path,
        require_signatures=require_signatures,
    )
    if verify_digest:
        declared_digest = _string(obj["digest"], path + ".digest", "invalid_digest")
        try:
            normalized = normalize_sha256(
                declared_digest,
                path=path + ".digest",
            )
        except IndexFormatError as error:
            raise _wrap_index_error(error) from error
        actual = lockfile_digest(lockfile)
        if normalized != actual:
            raise DigestMismatchError(
                f"declared digest {normalized} does not match {actual}",
                path=path + ".digest",
                code="digest_mismatch",
            )
    return lockfile


def parse_lockfile(
    data: str | bytes | bytearray,
    *,
    verify_digest: bool = True,
    require_signatures: bool = True,
    require_canonical: bool = False,
) -> Lockfile:
    """Parse a lockfile, normalize it, and verify its self-digest."""

    value = strict_json_loads(data)
    lockfile = lockfile_from_mapping(
        value,
        verify_digest=verify_digest,
        require_signatures=require_signatures,
    )
    if require_canonical:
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
            raise TypeError("lockfile input must be str, bytes, or bytearray")
        expected = serialize_lockfile(
            lockfile,
            require_signatures=require_signatures,
        )
        if text != expected:
            raise ValidationError(
                "lockfile is not in canonical serialized form",
                code="non_canonical",
            )
    return lockfile


def canonicalize_lockfile(
    data: str | bytes | bytearray,
    *,
    require_signatures: bool = True,
) -> str:
    return serialize_lockfile(
        parse_lockfile(
            data,
            require_signatures=require_signatures,
        ),
        require_signatures=require_signatures,
    )


def load_lockfile(path: str, **options: Any) -> Lockfile:
    from pathlib import Path

    return parse_lockfile(Path(path).read_bytes(), **options)


def dump_lockfile(
    lockfile: Lockfile,
    path: str,
    *,
    require_signatures: bool = True,
) -> None:
    from pathlib import Path

    Path(path).write_bytes(
        serialize_lockfile_bytes(
            lockfile,
            require_signatures=require_signatures,
        )
    )


def locked_package_payload_bytes(package: LockedPackage) -> bytes:
    canonical = validate_locked_package(package, require_signature=False)
    return canonical.payload_bytes()


def index_package_payload(record: PackageRecord) -> dict[str, Any]:
    try:
        canonical = validate_package(record)
    except IndexFormatError as error:
        raise _wrap_index_error(error) from error
    return {
        "format": INDEX_PACKAGE_PAYLOAD_FORMAT,
        "package": package_to_mapping(canonical),
    }


def index_package_payload_bytes(record: PackageRecord) -> bytes:
    return canonical_json_bytes(index_package_payload(record))


def _legacy_package_payload_bytes(package: LockedPackage | PackageRecord) -> bytes:
    if isinstance(package, LockedPackage):
        body = validate_locked_package(package, require_signature=False).payload()
        body["format"] = _LEGACY_PACKAGE_PAYLOAD_FORMAT
    else:
        body = index_package_payload(package)
        body["format"] = _LEGACY_INDEX_PACKAGE_PAYLOAD_FORMAT
    return canonical_json_bytes(body)


def canonical_index_payload(snapshot: Snapshot) -> bytes:
    canonical = validate_snapshot(snapshot)
    return canonical_json_bytes(canonical.body())


def canonical_package_payload(
    package: LockedPackage | PackageRecord,
) -> bytes:
    """Return canonical signed bytes for a locked or index package value."""

    if isinstance(package, LockedPackage):
        return locked_package_payload_bytes(package)
    if isinstance(package, PackageRecord):
        return index_package_payload_bytes(package)
    raise _fail(
        "expected a LockedPackage or PackageRecord value",
        "package",
        "invalid_type",
    )


def package_payload_digest(
    package: LockedPackage | PackageRecord,
) -> str:
    return sha256_bytes(canonical_package_payload(package))


def canonicalize_payload(payload: Any) -> bytes:
    """Canonicalize bytes, text, or JSON-compatible signed payloads."""

    try:
        return merge_input(payload)
    except (LockTrustError, TypeError, ValueError) as error:
        if isinstance(error, LockTrustError):
            raise
        raise ValidationError(
            f"signed payload is not canonical JSON encodable: {error}",
            code="invalid_payload",
        ) from error


def canonical_signing_payload(payload: Any) -> bytes:
    """Return the canonical signed bytes for a model value or raw payload."""

    if isinstance(payload, LockedPackage):
        return locked_package_payload_bytes(payload)
    if isinstance(payload, PackageRecord):
        return index_package_payload_bytes(payload)
    if isinstance(payload, Snapshot):
        return canonical_index_payload(payload)
    if isinstance(payload, Lockfile):
        return canonical_lock_payload(payload)
    return canonicalize_payload(payload)


# Common import aliases used by registry tooling.
parse_lock = parse_lockfile
serialize_lock = serialize_lockfile
validate_lock = validate_lockfile
canonicalize_lock = canonicalize_lockfile


__all__ = [
    "DependencyEdge",
    "FORMAT",
    "INDEX_PACKAGE_PAYLOAD_FORMAT",
    "LOCK_FORMAT",
    "LockEntry",
    "LockFile",
    "LockedDependency",
    "LockedPackage",
    "Lockfile",
    "PACKAGE_PAYLOAD_FORMAT",
    "SUPPORTED_SIGNATURE_ALGORITHMS",
    "SignatureMetadata",
    "canonical_index_payload",
    "canonical_lock_payload",
    "canonical_package_payload",
    "canonical_signing_payload",
    "canonicalize_lockfile",
    "canonicalize_lock",
    "canonicalize_payload",
    "dependency_edge_from_mapping",
    "dump_lockfile",
    "index_package_payload",
    "index_package_payload_bytes",
    "load_lockfile",
    "lockfile_body",
    "lockfile_digest",
    "lockfile_from_mapping",
    "locked_package_from_mapping",
    "locked_package_payload_bytes",
    "package_payload_digest",
    "parse_lock",
    "parse_lockfile",
    "serialize_lock",
    "serialize_lockfile",
    "serialize_lockfile_bytes",
    "signature_from_mapping",
    "validate_dependency_edge",
    "validate_key_id",
    "validate_lock",
    "validate_lockfile",
    "validate_locked_package",
    "validate_signature_metadata",
]
