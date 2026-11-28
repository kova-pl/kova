"""Content-addressed cache and atomic staging tests."""

from __future__ import annotations

from _thread import RLock
from concurrent.futures import ThreadPoolExecutor
import errno
from io import FileIO
import multiprocessing
import os
from pathlib import Path
from queue import Queue
import signal
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Event
import unittest
from unittest.mock import patch

import support
from tools.registry.lock_trust import (
    ArtifactDigestMismatchError,
    CacheCorruptError,
    CacheMissingError,
    ContentAddressedCache,
    LockTrustError,
    sha256_bytes,
)
from tools.registry.lock_trust import cache as cache_module
from tools.registry.lock_trust.cache import _publication_lock


def _publish_after_fork(root: Path, data: bytes, parent_released) -> None:
    if not parent_released.wait(10):
        raise TimeoutError("parent did not release the publication lock")
    ContentAddressedCache(root).store_bytes(data)


def _fork_and_check_descriptor_closed(fd: int) -> int:
    child_pid = os.fork()
    if child_pid == 0:
        try:
            os.fstat(fd)
        except OSError as error:
            os._exit(0 if error.errno == errno.EBADF else 2)
        os._exit(1)
    _, status = os.waitpid(child_pid, 0)
    return os.waitstatus_to_exitcode(status)


def _repair_cache_in_child(root: Path, data: bytes, ready) -> None:
    cache = ContentAddressedCache(root)
    cache.store_bytes(b"unrelated artifact")
    with cache.atomic_writer(sha256_bytes(data)) as writer:
        writer.write(data)
        verify_staging = writer._verify_staging

        def signal_ready(writer_stat):
            result = verify_staging(writer_stat)
            ready.set()
            return result

        with patch.object(writer, "_verify_staging", side_effect=signal_ready):
            writer.commit()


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

    @unittest.skipUnless(hasattr(os, "register_at_fork"), "requires POSIX fork callbacks")
    def test_before_fork_callback_can_publish_to_cache(self) -> None:
        data = "artifact published before fork"
        # Use a fresh interpreter to register the callback before importing the cache.
        script = dedent("""\
            import os
            import sys

            def publish():
                cache.store_bytes(sys.argv[2].encode())

            os.register_at_fork(before=publish)
            from tools.registry.lock_trust import ContentAddressedCache

            cache = ContentAddressedCache(sys.argv[1])
            child_pid = os.fork()
            if child_pid == 0:
                os._exit(0)
            os.waitpid(child_pid, 0)
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root), data],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )
        self.assertEqual(self.cache.read(sha256_bytes(data.encode())), data.encode())

    @unittest.skipUnless(hasattr(os, "register_at_fork"), "requires POSIX fork callbacks")
    def test_fork_during_publication_descriptor_open(self) -> None:
        self.cache.ensure()
        target = self.cache.object_path(sha256_bytes(b"artifact opened during fork"))
        opened = Queue()
        finish_open = Event()
        fork_finished = Event()

        class ForkGuard(RLock):
            def acquire(self) -> bool:
                # The writer already holds the guard when the fork hook reaches it.
                finish_open.set()
                return super().acquire()

        class PausingFile(FileIO):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                opened.put(self.fileno())
                if not finish_open.wait(5):
                    raise TimeoutError("fork did not reach the descriptor guard")

        def hold_publication_lock() -> None:
            with _publication_lock(target):
                if not fork_finished.wait(5):
                    raise TimeoutError("fork did not finish")

        with patch.object(cache_module, "_publication_files_guard", ForkGuard()):
            with patch.object(cache_module, "FileIO", PausingFile):
                with ThreadPoolExecutor(max_workers=1) as executor:
                    writer = executor.submit(hold_publication_lock)
                    try:
                        status = _fork_and_check_descriptor_closed(opened.get(timeout=5))
                    finally:
                        finish_open.set()
                        fork_finished.set()
                    writer.result()

        self.assertEqual(status, 0, "child inherited the publication descriptor")

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_same_thread_fork_during_publication_descriptor_open(self) -> None:
        data = b"artifact opened on the forking thread"
        digest = sha256_bytes(data)
        child_status = None

        class ForkingFile(FileIO):
            def __init__(self, *args, **kwargs):
                nonlocal child_status
                super().__init__(*args, **kwargs)
                child_status = _fork_and_check_descriptor_closed(self.fileno())

        with patch.object(cache_module, "FileIO", ForkingFile):
            self.assertEqual(self.cache.store_bytes(data).digest, digest)

        self.assertEqual(child_status, 0, "child inherited the publication descriptor")
        self.assertEqual(self.cache.read(digest), data)

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_nested_fork_after_publication_open_audit_hook(self) -> None:
        # Audit hooks are permanent, so install the hook in a fresh interpreter.
        script = dedent("""\
            import errno
            from io import FileIO
            import os
            from pathlib import Path
            import sys

            from tools.registry.lock_trust import CacheError, cache

            target = Path(sys.argv[1])
            lock_path = target.with_suffix(".lock")
            owner_pid = os.getpid()
            child_pid = None

            def fork_before_open(event, args):
                global child_pid
                if event == "open" and args[0] in (lock_path, str(lock_path)):
                    child_pid = os.fork()

            class ForkAfterOpen(FileIO):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    if child_pid == 0:
                        fd = self.fileno()
                        nested_pid = os.fork()
                        if nested_pid == 0:
                            try:
                                os.fstat(fd)
                            except OSError as error:
                                os._exit(0 if error.errno == errno.EBADF else 2)
                            os._exit(1)
                        _, status = os.waitpid(nested_pid, 0)
                        assert os.waitstatus_to_exitcode(status) == 0, "nested child inherited the descriptor"

            sys.addaudithook(fork_before_open)
            cache.FileIO = ForkAfterOpen
            try:
                with cache._publication_lock(target):
                    assert os.getpid() == owner_pid
            except CacheError as error:
                assert child_pid == 0 and error.code == "cache_write_error"
                os._exit(0)

            assert child_pid is not None and child_pid > 0
            _, status = os.waitpid(child_pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root)],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_forked_commit_rollback_preserves_parent_staging(self) -> None:
        script = dedent("""\
            import os
            import sys

            from tools.registry.lock_trust import CacheError, ContentAddressedCache, sha256_bytes

            cache = ContentAddressedCache(sys.argv[1])
            data = b"artifact staged by the parent"
            digest = sha256_bytes(data)
            lock_path = cache.object_path(digest).with_suffix(".lock")
            child_pid = None

            def fork_before_open(event, args):
                global child_pid
                if event == "open" and args[0] in (lock_path, str(lock_path)):
                    child_pid = os.fork()
                    if child_pid:
                        # Let the child finish rolling back before the parent publishes.
                        _, status = os.waitpid(child_pid, 0)
                        assert os.waitstatus_to_exitcode(status) == 0

            sys.addaudithook(fork_before_open)
            try:
                with cache.atomic_writer(digest) as writer:
                    writer.write(data)
            except CacheError as error:
                assert child_pid == 0 and error.code == "cache_write_error"
                assert writer.temporary_path.is_file(), "child rollback removed parent staging"
                os._exit(0)

            assert child_pid is not None and child_pid > 0
            assert cache.read(digest) == data
            assert not cache.staging_files()
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root)],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_fork_before_staging_open_rolls_back_child_staging(self) -> None:
        # Audit hooks are permanent, so install the hook in a fresh interpreter.
        script = dedent("""\
            import os
            import sys

            from tools.registry.lock_trust import ContentAddressedCache

            cache = ContentAddressedCache(sys.argv[1])
            parent_writer = cache.atomic_writer()
            child_pid = None

            def fork_before_open(event, args):
                global child_pid
                if (
                    event == "open"
                    and child_pid is None
                    and str(args[0]).endswith(".part")
                    and args[2] & os.O_EXCL
                ):
                    child_pid = os.fork()
                    if child_pid:
                        # Let the child create and abort before the parent opens this path.
                        _, status = os.waitpid(child_pid, 0)
                        assert os.waitstatus_to_exitcode(status) == 0

            sys.addaudithook(fork_before_open)
            writer = cache.atomic_writer()
            if child_pid == 0:
                assert writer.temporary_path.is_file()
                writer.abort()
                assert not writer.temporary_path.exists(), "child staging survived abort"
                parent_writer.abort()
                assert parent_writer.temporary_path.is_file(), "child abort removed parent staging"
                os._exit(0)

            assert child_pid is not None and child_pid > 0
            writer.abort()
            parent_writer.abort()
            assert not cache.staging_files()
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root)],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_fork_before_staging_registration_rolls_back_child_staging(self) -> None:
        script = dedent("""\
            import os
            import sys
            from unittest.mock import patch

            from tools.registry.lock_trust import ContentAddressedCache, cache as cache_module

            cache = ContentAddressedCache(sys.argv[1])
            creation_type = cache_module._StagingCreation
            child_pid = None

            def fork_before_registration(*args, **kwargs):
                global child_pid
                # Constructor arguments have been evaluated, including any PID
                # captured before the attempt is registered for fork tracking.
                creation = creation_type(*args, **kwargs)
                child_pid = os.fork()
                if child_pid:
                    _, status = os.waitpid(child_pid, 0)
                    assert os.waitstatus_to_exitcode(status) == 0
                return creation

            with patch.object(cache_module, "_StagingCreation", fork_before_registration):
                writer = cache.atomic_writer()
            if child_pid == 0:
                assert cache.staging_files() == (writer.temporary_path,)
                writer.abort()
                assert not writer.temporary_path.exists(), "child staging survived abort"
                os._exit(0)

            assert child_pid is not None and child_pid > 0
            writer.abort()
            assert not cache.staging_files()
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root)],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_fork_after_staging_open_preserves_parent_staging(self) -> None:
        # Audit hooks are permanent, so install the hook in a fresh interpreter.
        script = dedent("""\
            import os
            import sys
            from unittest.mock import patch

            from tools.registry.lock_trust import ContentAddressedCache, sha256_bytes

            cache = ContentAddressedCache(sys.argv[1])
            data = b"artifact opened by the parent"
            digest = sha256_bytes(data)
            open_file = os.open
            child_pid = None

            def open_and_audit(path, flags, *args, **kwargs):
                fd = open_file(path, flags, *args, **kwargs)
                if flags & os.O_EXCL and str(path).endswith(".part"):
                    # Inject an audit event before mkstemp receives the open descriptor.
                    sys.audit("test.staging_opened", path)
                return fd

            def fork_after_open(event, args):
                global child_pid
                if event == "test.staging_opened":
                    assert os.path.isfile(args[0])
                    child_pid = os.fork()

            sys.addaudithook(fork_after_open)
            with patch.object(os, "open", open_and_audit):
                writer = cache.atomic_writer(digest)
            if child_pid == 0:
                writer.abort()
                assert writer.temporary_path.is_file(), "child abort removed parent staging"
                os._exit(0)

            assert child_pid is not None and child_pid > 0
            _, status = os.waitpid(child_pid, 0)
            assert os.waitstatus_to_exitcode(status) == 0
            writer.write(data)
            assert writer.commit().digest == digest
            assert cache.read(digest) == data
            assert not cache.staging_files()
        """)
        subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.cache.root)],
            cwd=support.REPO_ROOT,
            check=True,
            timeout=5,
        )

    @unittest.skipUnless(hasattr(os, "fork"), "requires POSIX fork")
    def test_forked_child_can_publish_after_parent_releases_lock(self) -> None:
        data = b"artifact published after fork"
        digest = sha256_bytes(data)
        self.cache.ensure()
        context = multiprocessing.get_context("fork")
        parent_released = context.Event()
        child = context.Process(
            target=_publish_after_fork,
            args=(self.cache.root, data, parent_released),
        )

        try:
            with _publication_lock(self.cache.object_path(digest)):
                child.start()
            parent_released.set()
            child.join(timeout=5)
            self.assertFalse(child.is_alive(), "child blocked on the publication lock")
            self.assertEqual(child.exitcode, 0)
            self.assertEqual(self.cache.read(digest), data)
        finally:
            if child.pid is not None:
                if child.is_alive():
                    child.kill()
                child.join()
            child.close()

    @unittest.skipIf(os.name == "nt", "requires POSIX publication locks")
    def test_tracking_memory_error_leaves_publication_file_unopened(self) -> None:
        data = b"artifact retried after tracking failure"
        digest = sha256_bytes(data)

        class FailingFileSet(set[FileIO]):
            def add(self, handle: FileIO) -> None:
                self.handle = handle
                if insert_before_failure:
                    super().add(handle)
                raise MemoryError("descriptor tracking failed")

        lock_path = self.cache.object_path(digest).with_suffix(".lock")
        for insert_before_failure in (False, True):
            with self.subTest(insert_before_failure=insert_before_failure):
                tracked = FailingFileSet()
                with patch.object(cache_module, "_publication_files", tracked):
                    with self.assertRaisesRegex(MemoryError, "descriptor tracking failed"):
                        self.cache.store_bytes(data)

                self.assertTrue(tracked.handle.closed)
                self.assertFalse(lock_path.exists())
                self.assertFalse(tracked)
                self.assertFalse(self.cache.has(digest))
                self.assertEqual(self.cache.staging_files(), ())

        self.assertEqual(self.cache.store_bytes(data).digest, digest)

    @unittest.skipIf(os.name == "nt", "requires POSIX publication locks")
    def test_sigint_at_descriptor_guard_exit_closes_publication_descriptor(self) -> None:
        data = b"artifact retried after SIGINT"
        digest = sha256_bytes(data)
        tracked: set[FileIO] = set()

        class InterruptingGuard(RLock):
            fd = None

            def __exit__(self, *args):
                super().__exit__(*args)
                if self.fd is None and tracked:
                    self.fd = next(iter(tracked)).fileno()
                    signal.raise_signal(signal.SIGINT)

        guard = InterruptingGuard()
        handler = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, handler)
        with patch.object(cache_module, "_publication_files", tracked):
            with patch.object(cache_module, "_publication_files_guard", guard):
                with self.assertRaises(KeyboardInterrupt):
                    self.cache.store_bytes(data)

        self.assertIsNotNone(guard.fd)
        with self.assertRaises(OSError) as closed:
            os.fstat(guard.fd)
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertFalse(tracked)
        self.assertFalse(self.cache.has(digest))
        self.assertEqual(self.cache.staging_files(), ())
        self.assertEqual(self.cache.store_bytes(data).digest, digest)

    def test_failed_publication_cannot_remove_another_process_repair(self) -> None:
        data = b"correct bytes"
        digest = sha256_bytes(data)
        target = self.cache.object_path(digest)
        verify = self.cache.verify
        context = multiprocessing.get_context("spawn")
        repair_ready = context.Event()
        repair = context.Process(
            target=_repair_cache_in_child,
            args=(self.cache.root, data, repair_ready),
        )

        def verify_failed_publication(published_digest: str):
            target.write_bytes(b"corrupt")
            try:
                return verify(published_digest)
            except CacheCorruptError:
                # Give the repair writer a chance to publish before rollback.
                repair.start()
                self.assertTrue(
                    repair_ready.wait(10), "independent write and repair staging did not finish"
                )
                repair.join(timeout=0.5)
                raise

        try:
            with patch.object(self.cache, "verify", side_effect=verify_failed_publication):
                with self.assertRaises(ArtifactDigestMismatchError):
                    self.cache.store_bytes(data, digest)
            repair.join(timeout=10)
            self.assertEqual(repair.exitcode, 0)
            self.assertEqual(self.cache.read(digest), data)
            self.assertEqual(self.cache.staging_files(), ())
        finally:
            if repair.pid is not None:
                if repair.is_alive():
                    repair.terminate()
                repair.join(timeout=5)
            repair.close()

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
