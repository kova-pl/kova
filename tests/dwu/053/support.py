"""Shared fixtures and constructors for the DWU 053 acceptance suite."""

from __future__ import annotations

from pathlib import Path
import sys


TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parents[2]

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
    name: str,
    version: str,
    *,
    digit: str = "a",
    kind: str = "tarball",
) -> Source:
    if kind == "git":
        return Source(
            kind="git",
            url=f"https://git.kovar.dev/{name}.git",
            artifact_digest="sha256:" + digit * 64,
            signature_key_id="ed25519:test-release",
            revision="1" * 40,
        )
    return Source(
        kind="tarball",
        url=f"https://pkg.kovar.dev/{name}-{version}.tar.zst",
        artifact_digest="sha256:" + digit * 64,
        signature_key_id="ed25519:test-release",
    )


def dependency(
    name: str,
    requirement: str,
    features: tuple[str, ...] = (),
) -> Dependency:
    return Dependency(name=name, requirement=requirement, features=features)


def package(
    name: str,
    version: str,
    *,
    normal: tuple[Dependency, ...] = (),
    dev: tuple[Dependency, ...] = (),
    build: tuple[Dependency, ...] = (),
    yanked: bool = False,
    yanked_reason: str | None = None,
    digit: str = "a",
) -> PackageRecord:
    return PackageRecord(
        name=name,
        version=version,
        source=source(name, version, digit=digit),
        dependencies=Dependencies(normal=normal, dev=dev, build=build),
        yanked=yanked,
        yanked_reason=yanked_reason,
    )


def snapshot(*packages: PackageRecord, epoch: int = 53) -> Snapshot:
    return Snapshot(epoch=epoch, packages=tuple(packages))


def ecosystem_snapshot() -> Snapshot:
    """A diamond whose highest left version conflicts with right."""

    return snapshot(
        package(
            "app",
            "1.0.0",
            normal=(
                dependency("left", "*"),
                dependency("right", "^1"),
            ),
        ),
        package(
            "left",
            "1.0.0",
            normal=(dependency("shared", "^1"),),
        ),
        package(
            "left",
            "2.0.0",
            normal=(dependency("shared", "^2"),),
        ),
        package(
            "right",
            "1.0.0",
            normal=(dependency("shared", "^1"),),
        ),
        package("shared", "1.0.0"),
        package("shared", "1.5.0"),
        package("shared", "2.0.0"),
    )


def unsatisfiable_snapshot() -> Snapshot:
    return snapshot(
        package(
            "app",
            "1.0.0",
            normal=(
                dependency("alpha", "^1"),
                dependency("beta", "^1"),
            ),
        ),
        package(
            "alpha",
            "1.0.0",
            normal=(dependency("shared", ">=1,<2"),),
        ),
        package(
            "beta",
            "1.0.0",
            normal=(dependency("shared", ">=2"),),
        ),
        package("shared", "1.0.0"),
        package("shared", "2.0.0"),
    )


def yanked_snapshot() -> Snapshot:
    return snapshot(
        package(
            "tool",
            "1.0.0",
            yanked=True,
            yanked_reason="superseded by 1.5.0",
        ),
        package("tool", "1.5.0"),
        package(
            "tool",
            "2.0.0",
            yanked=True,
            yanked_reason="security regression",
        ),
    )


def cycle_snapshot() -> Snapshot:
    return snapshot(
        package(
            "loop_a",
            "1.0.0",
            normal=(dependency("loop_b", "*"),),
        ),
        package(
            "loop_b",
            "1.0.0",
            normal=(dependency("loop_a", "*"),),
        ),
    )


def cycle_backtracking_snapshot() -> Snapshot:
    return snapshot(
        package(
            "cycle_root",
            "1.0.0",
            normal=(dependency("cycle_a", "*"),),
        ),
        package(
            "cycle_a",
            "1.0.0",
        ),
        package(
            "cycle_a",
            "2.0.0",
            normal=(dependency("cycle_b", "*"),),
        ),
        package(
            "cycle_b",
            "1.0.0",
            normal=(dependency("cycle_a", "*"),),
        ),
    )


def feature_snapshot() -> Snapshot:
    return snapshot(
        package(
            "feature_app",
            "1.0.0",
            normal=(
                dependency("feature_lib", "*", ("cli",)),
                dependency("feature_mid", "*"),
            ),
        ),
        package(
            "feature_mid",
            "1.0.0",
            normal=(dependency("feature_lib", "*", ("tls",)),),
        ),
        package("feature_lib", "1.0.0"),
    )
