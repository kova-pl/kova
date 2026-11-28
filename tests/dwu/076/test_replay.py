"""Lock construction, source cross-checks, and offline replay tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import support
from tools.registry.index_format import Snapshot
from tools.registry.solver import solve
from tools.registry.lock_trust import (
    CacheCorruptError,
    CacheMissingError,
    ContentAddressedCache,
    DependencyEdge,
    Lockfile,
    LockedPackage,
    LockTrustError,
    RevokedKeyError,
    TrustStore,
    UnknownKeyError,
    lock_snapshot,
    lockfile_from_resolution,
    parse_lockfile,
    replay_lockfile,
    serialize_lockfile,
    sha256_bytes,
    validate_lockfile,
    verify_lock_against_snapshot,
    verify_lockfile,
)


class LockConstructionTests(unittest.TestCase):
    def test_empty_lock_requires_explicit_unsigned_mode(self) -> None:
        empty = Lockfile(packages=())
        serialized = serialize_lockfile(empty, require_signatures=False)
        self.assertEqual(parse_lockfile(serialized, require_signatures=False), empty)
        with self.assertRaises(LockTrustError) as raised:
            verify_lockfile(empty, support.trust_store())
        self.assertEqual(raised.exception.code, "missing_signature")
        report = verify_lockfile(empty, support.trust_store(), require_signatures=False)
        self.assertFalse(report.signed)

    def test_lock_from_solver_resolution_records_exact_edges(self) -> None:
        snapshot = support.ecosystem_snapshot()
        resolution = solve(snapshot, {"app": "^1"})
        lockfile = lockfile_from_resolution(
            snapshot,
            resolution,
            signer=support.SIGNER,
        )
        self.assertEqual(
            [package.name for package in lockfile.packages],
            ["app", "lib", "util"],
        )
        self.assertEqual(
            lockfile.package("app").dependencies,
            (
                DependencyEdge("lib", "1.2.0"),
                DependencyEdge("util", "1.5.0"),
            ),
        )
        self.assertEqual(lockfile.index_digest, snapshot.digest)

    def test_lock_snapshot_matches_index_source_identity(self) -> None:
        snapshot = support.release_snapshot()
        lockfile = lock_snapshot(
            snapshot,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        verify_lock_against_snapshot(lockfile, snapshot)
        record = next(
            record
            for record in snapshot.packages
            if record.name == "http_client"
        )
        self.assertEqual(
            lockfile.package("http_client").artifact_digest,
            record.source.artifact_digest,
        )

    def test_lock_snapshot_backtracks_from_a_cyclic_version(self) -> None:
        snapshot = support.snapshot(
            support.package("app", "2.0.0", normal=(support.dependency("lib", "*"),)),
            support.package("app", "1.0.0"),
            support.package("lib", "1.0.0", normal=(support.dependency("app", "*"),)),
        )
        lockfile = lock_snapshot(snapshot, {"app": "*"}, signer=support.SIGNER)
        self.assertEqual(lockfile.versions, {"app": "1.0.0"})
        with self.assertRaises(LockTrustError) as raised:
            lock_snapshot(snapshot, {"app": "*"}, signer=support.SIGNER, allow_cycles=True)
        self.assertEqual(raised.exception.code, "invalid_option")

    def test_lock_is_independent_of_snapshot_input_order(self) -> None:
        snapshot = support.ecosystem_snapshot()
        reversed_snapshot = Snapshot(
            epoch=snapshot.epoch,
            packages=tuple(reversed(snapshot.packages)),
        )
        first = lock_snapshot(
            snapshot,
            {"app": "^1"},
            signer=support.SIGNER,
        )
        second = lock_snapshot(
            reversed_snapshot,
            {"app": "^1"},
            signer=support.SIGNER,
        )
        self.assertEqual(serialize_lockfile(first), serialize_lockfile(second))
        self.assertEqual(first.digest, second.digest)

    def test_dev_dependencies_are_excluded_by_default(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "app",
                "1.0.0",
                dev=(support.dependency("test_tool", "*"),),
            ),
            support.package("test_tool", "1.0.0"),
        )
        lockfile = lock_snapshot(
            snapshot,
            {"app": "*"},
            signer=support.SIGNER,
        )
        self.assertEqual(lockfile.package("app").dependencies, ())

    def test_lock_snapshot_consumes_dependency_groups_once(self) -> None:
        lockfile = lock_snapshot(
            support.ecosystem_snapshot(),
            {"app": "^1"},
            signer=support.SIGNER,
            dependency_groups=(group for group in ("normal",)),
        )
        self.assertEqual(
            lockfile.package("app").dependencies,
            (
                DependencyEdge("lib", "1.2.0"),
                DependencyEdge("util", "1.5.0"),
            ),
        )

    def test_include_dev_and_build_edges_match_solver_selection(self) -> None:
        snapshot = support.snapshot(
            support.package(
                "app",
                "1.0.0",
                dev=(support.dependency("test_tool", "*"),),
                build=(support.dependency("builder", "*"),),
            ),
            support.package("builder", "1.0.0"),
            support.package("test_tool", "1.0.0"),
        )
        lockfile = lock_snapshot(
            snapshot,
            {"app": "*"},
            signer=support.SIGNER,
            include_dev=True,
            include_build=True,
        )
        self.assertEqual(
            lockfile.package("app").dependencies,
            (
                DependencyEdge("builder", "1.0.0"),
                DependencyEdge("test_tool", "1.0.0"),
            ),
        )
        verify_lock_against_snapshot(
            lockfile,
            snapshot,
            dependency_groups=("normal", "dev", "build"),
        )

    def test_index_digest_can_be_omitted(self) -> None:
        lockfile = lock_snapshot(
            support.release_snapshot(),
            {"http_client": "^1.4"},
            signer=support.SIGNER,
            index_digest=False,
        )
        self.assertIsNone(lockfile.index_digest)

    def test_unresolved_dependency_is_rejected(self) -> None:
        snapshot = support.ecosystem_snapshot()
        with self.assertRaises(LockTrustError) as raised:
            lockfile_from_resolution(
                snapshot,
                {"app": "1.0.0"},
                signer=support.SIGNER,
            )
        self.assertEqual(raised.exception.code, "unresolved_dependency")

    def test_requirement_mismatch_in_resolution_is_rejected(self) -> None:
        snapshot = support.ecosystem_snapshot()
        with self.assertRaises(LockTrustError) as raised:
            lockfile_from_resolution(
                snapshot,
                {
                    "app": "1.0.0",
                    "lib": "2.0.0",
                    "util": "2.1.0",
                },
                signer=support.SIGNER,
            )
        self.assertEqual(
            raised.exception.code,
            "dependency_requirement_mismatch",
        )

    def test_unpublished_resolution_package_is_rejected(self) -> None:
        with self.assertRaises(LockTrustError) as raised:
            lockfile_from_resolution(
                support.ecosystem_snapshot(),
                {"missing": "1.0.0"},
                signer=support.SIGNER,
            )
        self.assertEqual(raised.exception.code, "unknown_package")

    def test_signing_with_the_wrong_identity_is_rejected(self) -> None:
        with self.assertRaises(LockTrustError) as raised:
            lock_snapshot(
                support.release_snapshot(),
                {"http_client": "^1.4"},
                signer=support.OTHER_SIGNER,
            )
        self.assertEqual(raised.exception.code, "signer_mismatch")

    def test_lock_can_use_per_package_signers(self) -> None:
        snapshot = support.snapshot(
            support.package("a", "1.0.0", key_id=support.KEY_ID),
            support.package("b", "1.0.0", key_id=support.OTHER_KEY_ID),
        )
        signatures = {}
        for record, signer in (
            (snapshot.packages[0], support.SIGNER),
            (snapshot.packages[1], support.OTHER_SIGNER),
        ):
            package = LockedPackage(
                name=record.name,
                version=record.version,
                source=record.source,
            )
            signatures[record.name] = signer.sign(package.payload_bytes())
        lockfile = lockfile_from_resolution(
            snapshot,
            {"a": "1.0.0", "b": "1.0.0"},
            signatures=signatures,
        )
        report = verify_lockfile(
            lockfile,
            TrustStore(
                (
                    support.SIGNER.trusted_key(),
                    support.OTHER_SIGNER.trusted_key(),
                )
            ),
            now=support.NOW,
        )
        self.assertEqual(
            report.key_ids,
            (support.OTHER_KEY_ID, support.KEY_ID),
        )


class SnapshotCrossCheckTests(unittest.TestCase):
    def test_source_substitution_is_rejected(self) -> None:
        snapshot = support.release_snapshot()
        lockfile = lock_snapshot(
            snapshot,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        package = lockfile.package("http_client")
        changed_source = replace(
            package.source,
            artifact_digest="sha256:" + "0" * 64,
        )
        provisional = replace(package, source=changed_source)
        resigned = replace(
            provisional,
            signature=support.SIGNER.sign(provisional.payload_bytes()),
        )
        tampered = Lockfile(
            packages=tuple(
                resigned if item.name == "http_client" else item
                for item in lockfile.packages
            ),
            index_digest=lockfile.index_digest,
        )
        validate_lockfile(tampered)
        with self.assertRaises(LockTrustError) as raised:
            verify_lock_against_snapshot(tampered, snapshot)
        self.assertEqual(raised.exception.code, "source_mismatch")

    def test_omitted_dependency_edge_is_rejected(self) -> None:
        snapshot = support.ecosystem_snapshot()
        lockfile = lock_snapshot(
            snapshot,
            {"app": "^1"},
            signer=support.SIGNER,
        )
        package = lockfile.package("app")
        provisional = replace(package, dependencies=())
        resigned = replace(
            provisional,
            signature=support.SIGNER.sign(provisional.payload_bytes()),
        )
        tampered = Lockfile(
            packages=tuple(
                resigned if item.name == "app" else item
                for item in lockfile.packages
            ),
            index_digest=lockfile.index_digest,
        )
        with self.assertRaises(LockTrustError) as raised:
            verify_lock_against_snapshot(tampered, snapshot)
        self.assertEqual(raised.exception.code, "missing_locked_dependency")

    def test_index_digest_mismatch_is_rejected(self) -> None:
        first = support.release_snapshot()
        second = support.ecosystem_snapshot()
        lockfile = lock_snapshot(
            first,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        with self.assertRaises(LockTrustError) as raised:
            verify_lock_against_snapshot(lockfile, second)
        self.assertEqual(raised.exception.code, "index_digest_mismatch")

    def test_locked_version_missing_from_index_is_rejected(self) -> None:
        snapshot = support.release_snapshot()
        lockfile = lock_snapshot(
            snapshot,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        narrowed = support.snapshot(
            support.package("json_core", "1.2.0"),
        )
        without_index_digest = Lockfile(packages=lockfile.packages)
        with self.assertRaises(LockTrustError) as raised:
            verify_lock_against_snapshot(without_index_digest, narrowed)
        self.assertEqual(raised.exception.code, "unknown_package")


class OfflineReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="kovar-dwu076-replay-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.snapshot = support.release_snapshot()
        self.lockfile = lock_snapshot(
            self.snapshot,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        self.artifacts = support.selected_artifacts(
            self.snapshot,
            self.lockfile,
        )
        self.cache = ContentAddressedCache(self.root / "cache")
        support.populate_cache(self.cache, self.artifacts)
        self.trust = support.trust_store()

    def test_offline_replay_verifies_every_artifact(self) -> None:
        result = replay_lockfile(
            self.lockfile,
            self.trust,
            self.cache,
            now=support.NOW,
            snapshot=self.snapshot,
        )
        self.assertTrue(result.ok)
        self.assertEqual(
            [artifact.name for artifact in result.artifacts],
            ["http_client", "json_core"],
        )
        self.assertEqual(
            {artifact.name: artifact.digest for artifact in result.artifacts},
            {
                package.name: package.artifact_digest
                for package in self.lockfile.packages
            },
        )
        self.assertEqual(result.packages, ("http_client", "json_core"))
        self.assertEqual(
            result.digests["http_client"],
            self.lockfile.package("http_client").artifact_digest,
        )

    def test_replay_materializes_only_after_all_artifacts_verify(self) -> None:
        output = self.root / "vendor"
        result = replay_lockfile(
            self.lockfile,
            self.trust,
            self.cache,
            output_dir=output,
            now=support.NOW,
        )
        for artifact in result.artifacts:
            self.assertIsNotNone(artifact.output_path)
            self.assertTrue(artifact.output_path.is_file())
            self.assertEqual(
                artifact.output_path.read_bytes(),
                self.artifacts[artifact.name],
            )

    def test_missing_artifact_blocks_replay_and_output(self) -> None:
        package = self.lockfile.package("json_core")
        self.cache.object_path(package.artifact_digest).unlink()
        output = self.root / "vendor"
        with self.assertRaises(CacheMissingError) as raised:
            replay_lockfile(
                self.lockfile,
                self.trust,
                self.cache,
                output_dir=output,
                now=support.NOW,
            )
        self.assertEqual(raised.exception.code, "cache_missing")
        self.assertFalse(output.exists())

    def test_corrupt_artifact_blocks_replay(self) -> None:
        package = self.lockfile.package("http_client")
        self.cache.object_path(package.artifact_digest).write_bytes(b"tampered")
        with self.assertRaises(CacheCorruptError) as raised:
            replay_lockfile(
                self.lockfile,
                self.trust,
                self.cache,
                now=support.NOW,
            )
        self.assertEqual(raised.exception.code, "cache_corrupt")

    def test_unknown_signer_is_rejected_before_cache_access(self) -> None:
        with self.assertRaises(UnknownKeyError):
            replay_lockfile(
                self.lockfile,
                TrustStore((support.OTHER_SIGNER.trusted_key(),)),
                ContentAddressedCache(self.root / "empty"),
                now=support.NOW,
            )

    def test_revoked_signer_is_rejected(self) -> None:
        with self.assertRaises(RevokedKeyError):
            replay_lockfile(
                self.lockfile,
                support.revoked_store(),
                self.cache,
                now=support.NOW,
            )

    def test_replay_accepts_canonical_lock_text(self) -> None:
        encoded = serialize_lockfile(self.lockfile)
        parsed = parse_lockfile(encoded, require_canonical=True)
        result = replay_lockfile(
            parsed,
            self.trust,
            self.cache,
            now=support.NOW,
        )
        self.assertEqual(result.lock_digest, self.lockfile.digest)

    def test_replay_can_be_explicitly_unsigned(self) -> None:
        unsigned = Lockfile(
            packages=tuple(
                replace(package, signature=None)
                for package in self.lockfile.packages
            ),
            index_digest=self.lockfile.index_digest,
        )
        result = replay_lockfile(
            unsigned,
            None,
            self.cache,
            verify_signatures=False,
        )
        self.assertIsNone(result.verification)
        self.assertEqual(result.artifacts[0].name, "http_client")

    def test_unsigned_replay_preserves_policy_for_snapshot_cross_check(self) -> None:
        unsigned = Lockfile(
            packages=tuple(
                replace(package, signature=None)
                for package in self.lockfile.packages
            ),
            index_digest=self.lockfile.index_digest,
        )
        result = replay_lockfile(
            unsigned,
            None,
            self.cache,
            verify_signatures=False,
            snapshot=self.snapshot,
        )
        self.assertIsNone(result.verification)
        self.assertEqual(result.packages, ("http_client", "json_core"))

    def test_replay_detects_artifact_digest_mismatch(self) -> None:
        expected = sha256_bytes(b"expected")
        package = LockedPackage(
            name="a",
            version="1.0.0",
            source=replace(
                support.source("a", "1.0.0"),
                artifact_digest=expected,
            ),
            signature=support.SIGNER.sign(
                LockedPackage(
                    name="a",
                    version="1.0.0",
                    source=replace(
                        support.source("a", "1.0.0"),
                        artifact_digest=expected,
                    ),
                ).payload_bytes()
            ),
        )
        lockfile = Lockfile(packages=(package,))
        self.cache.object_path(expected).parent.mkdir(parents=True, exist_ok=True)
        self.cache.object_path(expected).write_bytes(b"other")
        with self.assertRaises(CacheCorruptError):
            replay_lockfile(
                lockfile,
                self.trust,
                self.cache,
                now=support.NOW,
            )


if __name__ == "__main__":
    unittest.main()
