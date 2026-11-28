"""End-to-end integration with index_format and the dependency solver."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import support
from tools.registry.index_format import (
    Dependencies,
    PackageRecord,
    Snapshot,
    parse_ndjson,
    serialize_ndjson,
)
from tools.registry.solver import solve
from tools.registry.lock_trust import (
    ContentAddressedCache,
    Lockfile,
    TrustStore,
    canonical_index_payload,
    lock_snapshot,
    parse_lockfile,
    replay_lockfile,
    serialize_lockfile,
    verify_index,
    verify_lock_against_snapshot,
    verify_lockfile,
)


class RegistryIntegrationTests(unittest.TestCase):
    def test_ndjson_index_solver_lock_verify_and_replay(self) -> None:
        original = support.ecosystem_snapshot()
        parsed_index = parse_ndjson(serialize_ndjson(original))
        self.assertEqual(parsed_index.digest, original.digest)

        lockfile = lock_snapshot(
            parsed_index,
            {"app": "^1"},
            signer=support.SIGNER,
        )
        self.assertEqual(lockfile.index_digest, parsed_index.digest)
        verify_lock_against_snapshot(lockfile, parsed_index)
        verify_lockfile(lockfile, support.trust_store(), now=support.NOW)

        canonical = parse_lockfile(
            serialize_lockfile(lockfile),
            require_canonical=True,
        )
        artifacts = support.selected_artifacts(parsed_index, canonical)
        with tempfile.TemporaryDirectory(prefix="kovar-dwu076-e2e-") as directory:
            cache = ContentAddressedCache(Path(directory) / "cache")
            support.populate_cache(cache, artifacts)
            result = replay_lockfile(
                canonical,
                support.trust_store(),
                cache,
                now=support.NOW,
                snapshot=parsed_index,
            )
        self.assertEqual(result.lock_digest, lockfile.digest)
        self.assertEqual(
            [artifact.name for artifact in result.artifacts],
            ["app", "lib", "util"],
        )

    def test_signed_index_and_lock_share_the_same_snapshot_identity(self) -> None:
        snapshot = support.release_snapshot()
        index_signature = support.SIGNER.sign(
            canonical_index_payload(snapshot)
        )
        index_report = verify_index(
            snapshot,
            support.trust_store(),
            index_signature,
            now=support.NOW,
        )
        resolution = solve(snapshot, {"http_client": "^1.4"})
        lockfile = lock_snapshot(
            snapshot,
            {"http_client": "^1.4"},
            signer=support.SIGNER,
        )
        self.assertEqual(index_report.digest, lockfile.index_digest)
        self.assertEqual(
            [selection.name for selection in resolution.selections],
            [package.name for package in lockfile.packages],
        )

    def test_git_source_locks_and_replays_with_the_same_digest(self) -> None:
        record = PackageRecord(
            name="git_tool",
            version="1.0.0",
            source=support.source("git_tool", "1.0.0", kind="git"),
            dependencies=Dependencies(),
        )
        snapshot = Snapshot(epoch=76, packages=(record,))
        lockfile = lock_snapshot(
            snapshot,
            {"git_tool": "*"},
            signer=support.SIGNER,
        )
        locked = lockfile.package("git_tool")
        self.assertEqual(locked.source.kind, "git")
        self.assertEqual(locked.source.revision, "a" * 40)
        with tempfile.TemporaryDirectory(prefix="kovar-dwu076-git-") as directory:
            cache = ContentAddressedCache(Path(directory) / "cache")
            cache.store_bytes(
                support.artifact_for("git_tool", "1.0.0"),
                locked.artifact_digest,
            )
            result = replay_lockfile(
                lockfile,
                support.trust_store(),
                cache,
                now=support.NOW,
                snapshot=snapshot,
            )
        self.assertEqual(result.artifacts[0].digest, locked.artifact_digest)

    def test_lock_edges_are_the_solver_selection(self) -> None:
        snapshot = support.ecosystem_snapshot()
        resolution = solve(snapshot, {"app": "^1"})
        lockfile = lock_snapshot(
            snapshot,
            {"app": "^1"},
            signer=support.SIGNER,
        )
        versions = resolution.versions
        for package in lockfile.packages:
            for edge in package.dependencies:
                self.assertEqual(versions[edge.name], edge.version)

    def test_model_class_convenience_methods_delegate_correctly(self) -> None:
        snapshot = support.release_snapshot()
        resolution = solve(snapshot, {"http_client": "^1.4"})
        lockfile = Lockfile.from_resolution(
            snapshot,
            resolution,
            signer=support.SIGNER,
        )
        parsed = Lockfile.parse(lockfile.serialize(), require_canonical=True)
        store = TrustStore.parse(
            support.fixture_bytes("trust_store.json")
        )
        self.assertEqual(parsed.digest, lockfile.digest)
        self.assertEqual(parsed.verify(store, now=support.NOW).key_ids, (support.KEY_ID,))
        self.assertEqual(store.serialize(), support.fixture_bytes("trust_store.json").decode())


if __name__ == "__main__":
    unittest.main()
