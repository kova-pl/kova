"""Shared fixtures and constructors for the DWU 076 acceptance suite."""

from __future__ import annotations

from pathlib import Path
import sys


TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
FIXTURE_DIR = TEST_DIR / "fixtures"
MALFORMED_DIR = FIXTURE_DIR / "malformed"

for path in (REPO_ROOT, TEST_DIR):
    value = str(path)
    if value not in sys.path:
        sys.path.insert(0, value)

from tools.registry.index_format import (  # noqa: E402
    Dependencies,
    Dependency,
    PackageRecord,
    Snapshot,
    Source,
)
from tools.registry.lock_trust import (  # noqa: E402
    SigningKey,
    TrustStore,
    lock_snapshot,
    sha256_bytes,
)


KEY_ID = "ed25519:release-2026"
OTHER_KEY_ID = "ed25519:audit-2026"
SEED = bytes(range(32))
OTHER_SEED = bytes(range(32, 64))
EARLY = "2026-01-01T00:00:00Z"
NOW = "2026-11-29T00:00:00Z"
LATE = "2030-01-01T00:00:00Z"

SIGNER = SigningKey.from_seed(SEED, key_id=KEY_ID)
OTHER_SIGNER = SigningKey.from_seed(OTHER_SEED, key_id=OTHER_KEY_ID)


def artifact_for(name: str, version: str) -> bytes:
    return f"kovar-artifact:{name}@{version}\n".encode("utf-8")


def source(
    name: str,
    version: str,
    *,
    key_id: str = KEY_ID,
    kind: str = "tarball",
    payload: bytes | None = None,
) -> Source:
    data = artifact_for(name, version) if payload is None else payload
    if kind == "git":
        return Source(
            kind="git",
            url=f"https://git.kovar.dev/{name}.git",
            artifact_digest=sha256_bytes(data),
            signature_key_id=key_id,
            revision="a" * 40,
        )
    return Source(
        kind="tarball",
        url=f"https://pkg.kovar.dev/{name}-{version}.tar.zst",
        artifact_digest=sha256_bytes(data),
        signature_key_id=key_id,
    )


def dependency(
    name: str,
    requirement: str,
    features: tuple[str, ...] = (),
) -> Dependency:
    return Dependency(
        name=name,
        requirement=requirement,
        features=features,
    )


def package(
    name: str,
    version: str,
    *,
    normal: tuple[Dependency, ...] = (),
    dev: tuple[Dependency, ...] = (),
    build: tuple[Dependency, ...] = (),
    yanked: bool = False,
    yanked_reason: str | None = None,
    key_id: str = KEY_ID,
    payload: bytes | None = None,
) -> PackageRecord:
    return PackageRecord(
        name=name,
        version=version,
        source=source(
            name,
            version,
            key_id=key_id,
            payload=payload,
        ),
        dependencies=Dependencies(normal=normal, dev=dev, build=build),
        yanked=yanked,
        yanked_reason=yanked_reason,
    )


def snapshot(*packages: PackageRecord, epoch: int = 76) -> Snapshot:
    return Snapshot(epoch=epoch, packages=tuple(packages))


def ecosystem_snapshot() -> Snapshot:
    return snapshot(
        package(
            "app",
            "1.0.0",
            normal=(
                dependency("lib", "^1"),
                dependency("util", ">=1,<2"),
            ),
        ),
        package(
            "lib",
            "1.2.0",
            normal=(dependency("util", "^1"),),
        ),
        package(
            "lib",
            "2.0.0",
            normal=(dependency("util", "^2"),),
        ),
        package("util", "1.5.0"),
        package("util", "2.1.0"),
    )


def release_snapshot() -> Snapshot:
    return snapshot(
        package("json_core", "1.2.0"),
        package(
            "http_client",
            "1.4.3",
            normal=(dependency("json_core", "^1.2.0"),),
        ),
    )


def trust_store(*keys, **status_options) -> TrustStore:
    if keys:
        return TrustStore(tuple(keys))
    return TrustStore(
        (
            SIGNER.trusted_key(**status_options),
        )
    )


def revoked_store() -> TrustStore:
    return TrustStore((SIGNER.trusted_key(status="revoked"),))


def expired_store() -> TrustStore:
    return TrustStore((SIGNER.trusted_key(status="expired"),))


def expiring_store(expires_at: str = EARLY) -> TrustStore:
    return TrustStore((SIGNER.trusted_key(expires_at=expires_at),))


def signed_release_lock():
    return lock_snapshot(
        release_snapshot(),
        {"http_client": "^1.4"},
        signer=SIGNER,
    )


def selected_artifacts(snapshot_value: Snapshot, lockfile) -> dict[str, bytes]:
    records = {
        (record.name, record.version): record
        for record in snapshot_value.packages
    }
    result: dict[str, bytes] = {}
    for package_value in lockfile.packages:
        record = records[package_value.key]
        result[package_value.name] = artifact_for(
            record.name,
            record.version,
        )
    return result


def populate_cache(cache, artifacts: dict[str, bytes]) -> None:
    for data in artifacts.values():
        cache.store_bytes(data)


def fixture_bytes(name: str) -> bytes:
    return (FIXTURE_DIR / name).read_bytes()
