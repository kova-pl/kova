"""Build locks from registry resolutions and replay them without network I/O."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..index_format import (
    PackageRecord,
    SemVer,
    Snapshot,
    validate_package_name,
    validate_snapshot,
)
from ..index_format.errors import IndexFormatError
from ..solver.ranges import requirement_matches
from .cache import CacheEntry, ContentAddressedCache
from .canonical import canonical_json
from .errors import LockBuildError, ReplayError, ValidationError
from .model import (
    DependencyEdge,
    LockedPackage,
    Lockfile,
    SignatureMetadata,
    validate_lockfile,
)
from .trust import (
    SigningKey,
    TrustStore,
    VerificationResult,
    verify_lockfile,
)


_GROUPS = ("normal", "dev", "build")


def _fail(message: str, path: str, code: str) -> LockBuildError:
    return LockBuildError(message, path=path, code=code)


def _normalize_groups(
    dependency_groups: Iterable[str] | str,
    *,
    include_dev: bool = False,
    include_build: bool = False,
) -> tuple[str, ...]:
    if isinstance(dependency_groups, str):
        values = tuple(
            group.strip()
            for group in dependency_groups.split(",")
            if group.strip()
        )
    else:
        if isinstance(dependency_groups, (bytes, bytearray)):
            raise _fail(
                "dependency_groups must contain group names",
                "dependency_groups",
                "invalid_option",
            )
        try:
            values = tuple(dependency_groups)
        except TypeError as error:
            raise _fail(
                "dependency_groups must be an iterable of group names",
                "dependency_groups",
                "invalid_option",
            ) from error
    groups: set[str] = set()
    for group in values:
        if not isinstance(group, str) or group not in _GROUPS:
            raise _fail(
                f"dependency group must be one of {', '.join(_GROUPS)}",
                "dependency_groups",
                "invalid_option",
            )
        groups.add(group)
    if include_dev:
        groups.add("dev")
    if include_build:
        groups.add("build")
    return tuple(group for group in _GROUPS if group in groups)


def _resolution_versions(resolution: object) -> dict[str, str]:
    """Normalize common resolution shapes to a package-to-version mapping."""

    versions: dict[str, str] = {}

    def add(name: object, version: object) -> None:
        if not isinstance(name, str):
            raise _fail(
                "resolved package names must be strings",
                "resolution",
                "invalid_resolution",
            )
        if not isinstance(version, str):
            raise _fail(
                "resolved package versions must be strings",
                f"resolution.{name}",
                "invalid_resolution",
            )
        try:
            checked_name = validate_package_name(name)
        except IndexFormatError as error:
            raise _fail(
                error.message,
                error.path,
                error.code,
            ) from error
        try:
            checked_version = str(SemVer.parse(version))
        except IndexFormatError as error:
            raise _fail(
                error.message,
                error.path,
                error.code,
            ) from error
        if checked_name in versions:
            raise _fail(
                f"resolution selects {checked_name!r} more than once",
                f"resolution.{checked_name}",
                "duplicate_package",
            )
        versions[checked_name] = checked_version

    if isinstance(resolution, Mapping):
        for name, version in resolution.items():
            add(name, version)
    elif hasattr(resolution, "selections"):
        for selection in resolution.selections:
            record = getattr(selection, "record", None)
            if record is not None:
                add(record.name, record.version)
            else:
                add(getattr(selection, "name", None), getattr(selection, "version", None))
    elif isinstance(resolution, (str, bytes, bytearray)):
        raise _fail(
            "resolution must be a mapping, Resolution, or iterable",
            "resolution",
            "invalid_resolution",
        )
    else:
        try:
            values = tuple(resolution)
        except TypeError as error:
            raise _fail(
                "resolution must be a mapping, Resolution, or iterable",
                "resolution",
                "invalid_resolution",
            ) from error
        for item in values:
            record = getattr(item, "record", None)
            if record is not None:
                add(record.name, record.version)
            elif isinstance(item, PackageRecord):
                add(item.name, item.version)
            elif hasattr(item, "name") and hasattr(item, "version"):
                add(item.name, item.version)
            elif (
                isinstance(item, (tuple, list))
                and len(item) == 2
            ):
                add(item[0], item[1])
            elif isinstance(item, str) and "@" in item:
                name, version = item.split("@", 1)
                add(name, version)
            else:
                raise _fail(
                    "unsupported resolution entry",
                    "resolution",
                    "invalid_resolution",
                )
    return versions


def _signature_lookup(
    signatures: Mapping[object, SignatureMetadata] | None,
    *,
    name: str,
    version: str,
) -> SignatureMetadata | None:
    if signatures is None:
        return None
    if not isinstance(signatures, Mapping):
        raise _fail(
            "signatures must be a mapping",
            "signatures",
            "invalid_option",
        )
    exact = (name, version)
    qualified = f"{name}@{version}"
    found: list[SignatureMetadata] = []
    for key in (exact, qualified, name):
        if key in signatures:
            value = signatures[key]
            if not isinstance(value, SignatureMetadata):
                raise _fail(
                    "signature mapping values must be SignatureMetadata",
                    "signatures",
                    "invalid_type",
                )
            found.append(value)
    if len(found) > 1:
        unique = {(item.algorithm, item.key_id, item.value) for item in found}
        if len(unique) > 1:
            raise _fail(
                f"conflicting signatures for {qualified}",
                "signatures",
                "duplicate_signature",
            )
    return found[0] if found else None


def lockfile_from_resolution(
    snapshot: Snapshot,
    resolution: object,
    *,
    signatures: Mapping[object, SignatureMetadata] | None = None,
    signer: SigningKey | None = None,
    index_digest: bool | str | None = True,
    dependency_groups: Iterable[str] | str = ("normal",),
) -> Lockfile:
    """Create a signed lockfile from a snapshot and an existing resolution."""

    try:
        canonical_snapshot = validate_snapshot(snapshot)
    except IndexFormatError as error:
        raise ValidationError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error
    versions = _resolution_versions(resolution)
    groups = _normalize_groups(dependency_groups)
    records = {
        (record.name, record.version): record
        for record in canonical_snapshot.packages
    }
    selected_records: list[PackageRecord] = []
    for name in sorted(versions):
        key = (name, versions[name])
        record = records.get(key)
        if record is None:
            raise _fail(
                f"resolution selects unpublished package {name}@{versions[name]}",
                f"resolution.{name}",
                "unknown_package",
            )
        selected_records.append(record)

    packages: list[LockedPackage] = []
    for record in selected_records:
        edges: dict[str, DependencyEdge] = {}
        for group in groups:
            for dependency in getattr(record.dependencies, group):
                target = versions.get(dependency.name)
                if target is None:
                    raise _fail(
                        f"{record.name}@{record.version} requires unresolved "
                        f"dependency {dependency.name!r}",
                        f"resolution.{dependency.name}",
                        "unresolved_dependency",
                    )
                if not requirement_matches(dependency.requirement, target):
                    raise _fail(
                        f"{dependency.name}@{target} does not satisfy "
                        f"{dependency.requirement} required by "
                        f"{record.name}@{record.version}",
                        f"resolution.{dependency.name}",
                        "dependency_requirement_mismatch",
                    )
                edge = DependencyEdge(name=dependency.name, version=target)
                previous = edges.get(edge.name)
                if previous is not None and previous.version != edge.version:
                    raise _fail(
                        f"resolution selects multiple versions of {edge.name}",
                        f"resolution.{edge.name}",
                        "duplicate_package",
                    )
                edges[edge.name] = edge
        provisional = LockedPackage(
            name=record.name,
            version=record.version,
            source=record.source,
            dependencies=tuple(
                edges[name]
                for name in sorted(edges)
            ),
        )
        signature = _signature_lookup(
            signatures,
            name=record.name,
            version=record.version,
        )
        if signature is None and signer is not None:
            signature = signer.sign(provisional.payload_bytes())
        packages.append(
            LockedPackage(
                name=provisional.name,
                version=provisional.version,
                source=provisional.source,
                dependencies=provisional.dependencies,
                signature=signature,
            )
        )

    if index_digest is True:
        resolved_index_digest: str | None = canonical_snapshot.digest
    elif index_digest is False or index_digest is None:
        resolved_index_digest = None
    elif isinstance(index_digest, str):
        resolved_index_digest = index_digest
    else:
        raise _fail(
            "index_digest must be True, False, None, or a SHA-256 digest",
            "index_digest",
            "invalid_digest",
        )

    return validate_lockfile(
        Lockfile(
            packages=tuple(packages),
            index_digest=resolved_index_digest,
        ),
        require_signatures=True,
    )


def build_lockfile(
    snapshot: Snapshot,
    resolution: object,
    **options: Any,
) -> Lockfile:
    return lockfile_from_resolution(snapshot, resolution, **options)


create_lockfile = build_lockfile


def lock_snapshot(
    snapshot: Snapshot,
    requirements: object = None,
    *,
    signer: SigningKey | None = None,
    signatures: Mapping[object, SignatureMetadata] | None = None,
    index_digest: bool | str | None = True,
    dependency_groups: Iterable[str] | str = ("normal",),
    **solver_options: Any,
) -> Lockfile:
    """Resolve requirements to an acyclic graph and return a signed lockfile."""

    from ..solver import solve

    if solver_options.get("allow_cycles") is True:
        raise _fail(
            "lock creation requires an acyclic resolution",
            "allow_cycles",
            "invalid_option",
        )
    groups = _normalize_groups(
        dependency_groups,
        include_dev=bool(solver_options.get("include_dev", False)),
        include_build=bool(solver_options.get("include_build", False)),
    )
    resolution = solve(
        snapshot,
        requirements,
        dependency_groups=groups,
        **solver_options,
    )
    return lockfile_from_resolution(
        snapshot,
        resolution,
        signer=signer,
        signatures=signatures,
        index_digest=index_digest,
        dependency_groups=groups,
    )


find_lockfile = lock_snapshot
lockfile_from_snapshot = lockfile_from_resolution
lock = lock_snapshot


def verify_lock_against_snapshot(
    lockfile: Lockfile,
    snapshot: Snapshot,
    *,
    verify_dependencies: bool = True,
    require_signatures: bool = True,
    dependency_groups: Iterable[str] | str = ("normal",),
) -> tuple[LockedPackage, ...]:
    """Check identities, edges, and any recorded digest for snapshot consistency.

    Callers verifying the exact source snapshot must authenticate the lock's
    index digest independently of package signature verification.
    """

    canonical_lock = validate_lockfile(
        lockfile,
        require_signatures=require_signatures,
    )
    groups = _normalize_groups(dependency_groups)
    try:
        canonical_snapshot = validate_snapshot(snapshot)
    except IndexFormatError as error:
        raise ValidationError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error
    if (
        canonical_lock.index_digest is not None
        and canonical_lock.index_digest != canonical_snapshot.digest
    ):
        raise ValidationError(
            f"lockfile index digest {canonical_lock.index_digest} does not "
            f"match {canonical_snapshot.digest}",
            path="lockfile.index_digest",
            code="index_digest_mismatch",
        )
    records = {
        (record.name, record.version): record
        for record in canonical_snapshot.packages
    }
    for index, package in enumerate(canonical_lock.packages):
        record = records.get(package.key)
        if record is None:
            raise ValidationError(
                f"locked package {package.name}@{package.version} is not in the index",
                path=f"lockfile.packages[{index}]",
                code="unknown_package",
            )
        if package.source != record.source:
            raise ValidationError(
                f"locked source identity for {package.name}@{package.version} "
                "does not match the index",
                path=f"lockfile.packages[{index}].source",
                code="source_mismatch",
            )
        if verify_dependencies:
            locked_edges = {
                edge.name: edge
                for edge in package.dependencies
            }
            for group in groups:
                for dependency in getattr(record.dependencies, group):
                    edge = locked_edges.get(dependency.name)
                    if edge is None:
                        raise ValidationError(
                            f"lockfile omits {group} dependency "
                            f"{package.name} -> {dependency.name}",
                            path=f"lockfile.packages[{index}].dependencies",
                            code="missing_locked_dependency",
                        )
                    if not requirement_matches(
                        dependency.requirement,
                        edge.version,
                    ):
                        raise ValidationError(
                            f"locked edge {package.name} -> "
                            f"{edge.name}@{edge.version} does not satisfy "
                            f"the index requirement {dependency.requirement}",
                            path=f"lockfile.packages[{index}].dependencies",
                            code="dependency_version_mismatch",
                        )
            for edge in package.dependencies:
                candidates = [
                    dependency
                    for group in _GROUPS
                    for dependency in getattr(record.dependencies, group)
                    if dependency.name == edge.name
                ]
                if not candidates:
                    raise ValidationError(
                        f"locked edge {package.name} -> {edge.name} is not "
                        "declared by the index record",
                        path=f"lockfile.packages[{index}].dependencies",
                        code="missing_index_dependency",
                    )
                if not any(
                    requirement_matches(dependency.requirement, edge.version)
                    for dependency in candidates
                ):
                    raise ValidationError(
                        f"locked edge {package.name} -> {edge.name}@{edge.version} "
                        "does not satisfy the index requirement",
                        path=f"lockfile.packages[{index}].dependencies",
                        code="dependency_version_mismatch",
                    )
    return canonical_lock.packages


verify_lockfile_against_index = verify_lock_against_snapshot


@dataclass(frozen=True, slots=True)
class ReplayArtifact:
    """One lockfile artifact verified in the cache and optionally materialized."""

    name: str
    version: str
    digest: str
    size: int
    cache_path: Path
    output_path: Path | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.name, self.version)

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "cache_path": str(self.cache_path),
            "digest": self.digest,
            "name": self.name,
            "size": self.size,
            "version": self.version,
        }
        if self.output_path is not None:
            result["output_path"] = str(self.output_path)
        return result


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """A deterministic offline replay report."""

    lock_digest: str
    index_digest: str | None
    artifacts: tuple[ReplayArtifact, ...]
    verification: VerificationResult | None = None

    @property
    def ok(self) -> bool:
        return True

    @property
    def valid(self) -> bool:
        return True

    @property
    def packages(self) -> tuple[str, ...]:
        return tuple(artifact.name for artifact in self.artifacts)

    @property
    def digests(self) -> dict[str, str]:
        return {
            artifact.name: artifact.digest
            for artifact in self.artifacts
        }

    def artifact(self, name: str) -> ReplayArtifact:
        for artifact in self.artifacts:
            if artifact.name == name:
                return artifact
        raise KeyError(name)

    def __iter__(self):
        return iter(self.artifacts)

    def __len__(self) -> int:
        return len(self.artifacts)

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "artifacts": [artifact.to_mapping() for artifact in self.artifacts],
            "lock_digest": self.lock_digest,
            "ok": True,
            "packages": len(self.artifacts),
        }
        if self.index_digest is not None:
            result["index_digest"] = self.index_digest
        if self.verification is not None:
            result["key_ids"] = list(self.verification.key_ids)
        return result

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())


def replay_lockfile(
    lockfile: Lockfile,
    trust_store: TrustStore | None,
    cache: ContentAddressedCache,
    *,
    output_dir: str | Path | None = None,
    now: Any = None,
    verify_signatures: bool = True,
    snapshot: Snapshot | None = None,
    dependency_groups: Iterable[str] | str = ("normal",),
) -> ReplayResult:
    """Verify and replay a lock from the local cache without network access."""

    canonical = validate_lockfile(
        lockfile,
        require_signatures=verify_signatures,
    )
    verification: VerificationResult | None = None
    if verify_signatures:
        if trust_store is None:
            raise ReplayError(
                "offline replay requires a trust store",
                path="trust_store",
                code="missing_trust_store",
            )
        verification = verify_lockfile(
            canonical,
            trust_store,
            now=now,
            require_signatures=True,
        )
    if snapshot is not None:
        verify_lock_against_snapshot(
            canonical,
            snapshot,
            require_signatures=verify_signatures,
            dependency_groups=dependency_groups,
        )

    cache_entries: list[tuple[LockedPackage, CacheEntry]] = []
    for package in canonical.packages:
        entry = cache.verify(package.artifact_digest)
        cache_entries.append((package, entry))

    output_paths: dict[str, Path] = {}
    if output_dir is not None:
        output_cache = ContentAddressedCache(output_dir)
        for package, entry in cache_entries:
            data = cache.read(entry.digest)
            output_entry = output_cache.store_bytes(data, entry.digest)
            output_paths[package.name] = output_entry.path

    artifacts = tuple(
        ReplayArtifact(
            name=package.name,
            version=package.version,
            digest=entry.digest,
            size=entry.size,
            cache_path=entry.path,
            output_path=output_paths.get(package.name),
        )
        for package, entry in cache_entries
    )
    return ReplayResult(
        lock_digest=canonical.digest,
        index_digest=canonical.index_digest,
        artifacts=artifacts,
        verification=verification,
    )


replay = replay_lockfile
offline_replay = replay_lockfile
replay_to_directory = replay_lockfile


__all__ = [
    "ReplayArtifact",
    "ReplayResult",
    "build_lockfile",
    "create_lockfile",
    "find_lockfile",
    "lock_snapshot",
    "lock",
    "lockfile_from_resolution",
    "lockfile_from_snapshot",
    "offline_replay",
    "replay",
    "replay_lockfile",
    "replay_to_directory",
    "verify_lock_against_snapshot",
    "verify_lockfile_against_index",
]
