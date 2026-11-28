"""Shared fixtures and constructors for the DWU 014 acceptance suite."""

from __future__ import annotations

from pathlib import Path
import sys


TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]
GOLDEN_DIR = TEST_DIR / "fixtures" / "golden"
MALFORMED_DIR = TEST_DIR / "fixtures" / "malformed"
GOLDEN_JSON = GOLDEN_DIR / "index_snapshot.json"
GOLDEN_NDJSON = GOLDEN_DIR / "index_snapshot.ndjson"
GOLDEN_DIGEST = (
    "sha256:22b442b7e2496f4bb980f7a4951207164c45ee7216414c686d08a63c85bb6d0f"
)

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


def source(
    *,
    kind: str = "tarball",
    name: str = "demo",
    version: str = "1.0.0",
    digit: str = "c",
    key_id: str = "ed25519:demo",
    revision: str | None = None,
) -> Source:
    if kind == "git":
        url = f"https://git.kovar.dev/{name}.git"
    else:
        url = f"https://pkg.kovar.dev/artifacts/{name}-{version}.tar.zst"
    return Source(
        kind=kind,
        url=url,
        artifact_digest="sha256:" + digit * 64,
        signature_key_id=key_id,
        revision=revision,
    )


def package(
    *,
    name: str = "demo",
    version: str = "1.0.0",
    record_source: Source | None = None,
    dependencies: Dependencies | None = None,
    yanked: bool = False,
    yanked_reason: str | None = None,
) -> PackageRecord:
    return PackageRecord(
        name=name,
        version=version,
        source=record_source or source(name=name, version=version),
        dependencies=dependencies or Dependencies(),
        yanked=yanked,
        yanked_reason=yanked_reason,
    )


def snapshot(*packages: PackageRecord, epoch: int = 7) -> Snapshot:
    return Snapshot(epoch=epoch, packages=tuple(packages))
