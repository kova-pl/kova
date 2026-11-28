"""Content-addressed cache and atomic staging tests."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import support  # noqa: F401
from tools.registry.lock_trust import (
    ArtifactDigestMismatchError,
    CacheCorruptError,
    CacheMissingError,
    ContentAddressedCache,
    LockTrustError,
    sha256_bytes,
)


class CacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="kovar-dwu076-cache-")
        self.addCleanup(self.directory.cleanup)
        self.cache = ContentAddressedCache(Path(self.directory.name) / "cache")

    def test_store_read_and_verify_round_trip(self) -> None:
        data = b"artifact bytes"
        digest = sha256_bytes(data)
        entry = self.cache.store_bytes(data)
        self.assertEqual(entry.digest, digest)
        self.assertEqual(entry.path, self.cache.object_path(digest))
        self.assertEqual(entry.size, len(data))
        self.assertEqual(self.cache.read(digest), data)
        self.assertEqual(self.cache.verify(digest), entry)
        self.assertTrue(self.cache.has(digest))
        self.assertEqual(self.cache.require(digest), entry.path)

    def test_writer_commit_is_idempotent(self) -> None:
        writer = self.cache.atomic_writer()
        writer.write(b"idempotent")
        first = writer.commit()
        second = writer.commit()
        self.assertEqual(first, second)
        self.assertEqual(self.cache.read(first.digest), b"idempotent")

    def test_commit_rejects_staging_bytes_changed_after_write(self) -> None:
        data = b"accepted artifact bytes"
        expected = sha256_bytes(data)
        writer = self.cache.atomic_writer(expected)
        writer.write(data)
        writer._handle.flush()
        writer.temporary_path.write_bytes(b"tampered staging bytes")
        with self.assertRaises(ArtifactDigestMismatchError) as raised:
            writer.commit()
        self.assertEqual(raised.exception.code, "artifact_digest_mismatch")
        self.assertFalse(self.cache.has(expected))
        self.assertEqual(self.cache.staging_files(), ())

    def test_commit_rejects_changed_staging_when_digest_was_inferred(self) -> None:
        writer = self.cache.atomic_writer()
        writer.write(b"accepted artifact bytes")
        writer._handle.flush()
        writer.temporary_path.write_bytes(b"tampered staging bytes")
        with self.assertRaises(ArtifactDigestMismatchError):
            writer.commit()
        self.assertEqual(self.cache.verify_all(), ())
        self.assertEqual(self.cache.staging_files(), ())

    def test_expected_digest_mismatch_never_commits(self) -> None:
        expected = sha256_bytes(b"expected")
        with self.assertRaises(ArtifactDigestMismatchError) as raised:
            self.cache.store_bytes(b"actual", expected)
        self.assertEqual(raised.exception.code, "artifact_digest_mismatch")
        self.assertFalse(self.cache.has(expected))
        self.assertEqual(self.cache.staging_files(), ())

    def test_interrupted_fetch_does_not_commit(self) -> None:
        data = b"partial fetch"
        expected = sha256_bytes(data)
        with self.assertRaises(RuntimeError):
            with self.cache.atomic_writer(expected) as writer:
                writer.write(data[:4])
                raise RuntimeError("connection interrupted")
        self.assertFalse(self.cache.has(expected))
        self.assertEqual(self.cache.staging_files(), ())
        self.assertEqual(self.cache.verify_all(), ())

    def test_interrupted_fetch_preserves_an_existing_committed_object(self) -> None:
        data = b"committed bytes"
        digest = sha256_bytes(data)
        self.cache.store_bytes(data)
        with self.assertRaises(RuntimeError):
            with self.cache.atomic_writer(digest) as writer:
                writer.write(data[:5])
                raise RuntimeError("connection interrupted")
        self.assertEqual(self.cache.read(digest), data)
        self.assertEqual(self.cache.staging_files(), ())

    def test_staging_left_by_a_crash_is_not_a_committed_entry(self) -> None:
        self.cache.ensure()
        leftover = self.cache.staging_dir / ".fetch-crashed.part"
        leftover.write_bytes(b"partial")
        self.assertEqual(self.cache.staging_files(), (leftover,))
        self.assertEqual(self.cache.verify_all(), ())
        self.assertEqual(self.cache.clear_staging(), 1)
        self.assertFalse(leftover.exists())

    def test_missing_artifact_is_explicit(self) -> None:
        digest = sha256_bytes(b"absent")
        with self.assertRaises(CacheMissingError) as raised:
            self.cache.verify(digest)
        self.assertEqual(raised.exception.code, "cache_missing")
        with self.assertRaises(CacheMissingError):
            self.cache.read(digest)

    def test_corrupt_artifact_is_explicit(self) -> None:
        data = b"original"
        digest = sha256_bytes(data)
        self.cache.store_bytes(data)
        self.cache.object_path(digest).write_bytes(b"tampered")
        with self.assertRaises(CacheCorruptError) as raised:
            self.cache.verify(digest)
        self.assertEqual(raised.exception.code, "cache_corrupt")
        with self.assertRaises(CacheCorruptError):
            self.cache.read(digest)

    def test_scan_reports_corrupt_and_verified_entries(self) -> None:
        good = self.cache.store_bytes(b"good")
        bad_digest = sha256_bytes(b"bad")
        self.cache.store_bytes(b"bad")
        self.cache.object_path(bad_digest).write_bytes(b"changed")
        scan = self.cache.scan()
        self.assertFalse(scan.ok)
        self.assertEqual([entry.digest for entry in scan.entries], [good.digest])
        self.assertEqual(scan.corrupt[0][0], bad_digest)
        self.assertEqual(scan.to_mapping()["ok"], False)

    def test_atomic_commit_repairs_a_corrupt_preexisting_object(self) -> None:
        data = b"correct bytes"
        digest = sha256_bytes(data)
        self.cache.store_bytes(data)
        self.cache.object_path(digest).write_bytes(b"corrupt")
        with self.assertRaises(CacheCorruptError):
            self.cache.verify(digest)
        entry = self.cache.store_bytes(data, digest)
        self.assertEqual(entry.digest, digest)
        self.assertEqual(self.cache.read(digest), data)

    def test_store_file_imports_without_learning_the_digest_first(self) -> None:
        source = Path(self.directory.name) / "artifact.bin"
        data = b"file artifact" * 100
        source.write_bytes(data)
        entry = self.cache.store_file(source)
        self.assertEqual(entry.digest, sha256_bytes(data))
        self.assertEqual(self.cache.read(entry.digest), data)
        with self.assertRaises(ArtifactDigestMismatchError):
            self.cache.store_file(source, sha256_bytes(b"different"))

    def test_verify_artifacts_is_sorted_and_all_or_nothing(self) -> None:
        first = self.cache.store_bytes(b"first")
        second = self.cache.store_bytes(b"second")
        entries = self.cache.verify_artifacts(
            (second.digest, first.digest)
        )
        self.assertEqual(
            [entry.digest for entry in entries],
            sorted([first.digest, second.digest]),
        )
        with self.assertRaises(CacheMissingError):
            self.cache.verify_artifacts(
                (first.digest, sha256_bytes(b"missing"))
            )

    def test_invalid_digest_is_rejected_before_filesystem_work(self) -> None:
        with self.assertRaises(LockTrustError) as raised:
            self.cache.verify("not-a-digest")
        self.assertEqual(raised.exception.code, "invalid_digest")


if __name__ == "__main__":
    unittest.main()
