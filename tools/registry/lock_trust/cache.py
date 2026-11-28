"""Content-addressed artifact cache with atomic commit semantics."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from io import FileIO
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import RLock, local
from typing import Any

from ..index_format import normalize_sha256
from ..index_format.errors import IndexFormatError
from .canonical import canonical_json, sha256_bytes
from .errors import (
    ArtifactDigestMismatchError,
    CacheCorruptError,
    CacheError,
    CacheMissingError,
    ValidationError,
)


CACHE_LAYOUT = "sha256"
_OBJECT_NAME_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_CHUNK_SIZE = 1024 * 1024
_publication_files: set[FileIO] = set()
_publication_files_guard = RLock()
_staging_creation = local()


@dataclass(slots=True)
class _StagingCreation:
    prefix: str
    pid: int
    path: str | None = None
    at_fork: tuple[int, tuple[int, int] | None] | None = None

    def snapshot_before_fork(self) -> None:
        if self.path is None or self.at_fork is not None:
            return
        # Sample while the forking process is still inside mkstemp. The parent
        # could resume and open a previously absent path as soon as fork returns.
        try:
            stat = os.lstat(self.path)
        except FileNotFoundError:
            return
        except OSError:
            # Preserve the parent's claim if the path cannot be inspected.
            identity = None
        else:
            identity = (stat.st_dev, stat.st_ino)
        self.at_fork = (self.pid, identity)


def _remember_staging_candidate(event: str, args: tuple[Any, ...]) -> None:
    if event != "tempfile.mkstemp" or not args or not isinstance(args[0], str):
        return
    active = getattr(_staging_creation, "active", ())
    if not active:
        return
    creation = active[-1]
    if os.path.basename(args[0]).startswith(creation.prefix):
        creation.path = args[0]
        creation.at_fork = None


def _snapshot_staging_before_fork() -> None:
    for creation in getattr(_staging_creation, "active", ()):
        creation.snapshot_before_fork()


def _resume_staging_after_fork() -> None:
    pid = os.getpid()
    for creation in getattr(_staging_creation, "active", ()):
        # Pending opens will run in the child. An inherited descriptor retains
        # the PID in its matching snapshot.
        creation.pid = pid


def _create_staging_file(directory: Path) -> tuple[int, str, int]:
    # A per-call prefix scopes the audit event to this mkstemp, even if an
    # audit hook creates another temporary file in the same directory.
    creation = _StagingCreation(prefix=f".fetch-{os.urandom(8).hex()}-", pid=os.getpid())
    active = getattr(_staging_creation, "active", None)
    if active is None:
        active = _staging_creation.active = []
    active.append(creation)
    try:
        descriptor, path = tempfile.mkstemp(
            prefix=creation.prefix, suffix=".part", dir=directory,
        )
    finally:
        active.pop()

    owner_pid = creation.pid
    if creation.at_fork is not None:
        fork_pid, identity = creation.at_fork
        if fork_pid != owner_pid:
            # An exclusive open may retry, or a colliding file may have been
            # removed before the open. Bind the snapshot to the returned inode.
            try:
                stat = os.fstat(descriptor)
            except BaseException:
                os.close(descriptor)
                raise
            if identity is None or identity == (stat.st_dev, stat.st_ino):
                owner_pid = fork_pid
    return descriptor, path, owner_pid


def _close_inherited_publication_files() -> None:
    global _publication_files_guard

    for handle in _publication_files.copy():
        # An open audit hook can fork before FileIO receives its descriptor.
        # Keep that registration until the initializer's caller cleans it up.
        if handle.closed:
            continue
        try:
            handle.close()
        except OSError:
            pass
        _publication_files.discard(handle)
    _publication_files_guard = RLock()


if hasattr(os, "register_at_fork"):
    sys.addaudithook(_remember_staging_candidate)
    os.register_at_fork(
        before=_snapshot_staging_before_fork,
        after_in_child=_resume_staging_after_fork,
    )
    # Keep descriptor updates atomic with fork. The guard is reentrant so
    # other before-fork callbacks can publish on the forking thread.
    os.register_at_fork(
        before=lambda: _publication_files_guard.acquire(),
        after_in_parent=lambda: _publication_files_guard.release(),
        after_in_child=_close_inherited_publication_files,
    )


def _normalize_digest(
    digest: str,
    *,
    path: str = "digest",
) -> tuple[str, str]:
    try:
        normalized = normalize_sha256(digest, path=path)
    except IndexFormatError as error:
        raise ValidationError(
            error.message,
            path=error.path,
            code=error.code,
        ) from error
    return normalized, normalized.split(":", 1)[1]


def _hash_path(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
            size += len(chunk)
    return hasher.hexdigest(), size


def _hash_descriptor(descriptor: int) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    while True:
        chunk = os.read(descriptor, _CHUNK_SIZE)
        if not chunk:
            break
        hasher.update(chunk)
        size += len(chunk)
    return hasher.hexdigest(), size


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


@contextmanager
def _publication_lock(target: Path) -> Iterator[None]:
    # Keep the sidecar in place so waiters and new writers lock the same file.
    lock_path = target.with_suffix(".lock")
    if os.name == "nt":
        import msvcrt

        with lock_path.open("a+b") as handle:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    owner_pid = os.getpid()
    # Register the unopened FileIO first. Its native initializer opens the file
    # directly into the tracked object, so a reentrant fork can close it too.
    handle = FileIO.__new__(FileIO)
    try:
        with _publication_files_guard:
            _publication_files.add(handle)
            handle.__init__(lock_path, "a+b")
        if os.getpid() != owner_pid:
            raise CacheError(
                "cache publication was interrupted by a fork",
                path=str(target),
                code="cache_write_error",
            )
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.getpid() == owner_pid:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        with _publication_files_guard:
            try:
                handle.close()
            finally:
                _publication_files.discard(handle)


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """One verified content-addressed cache object."""

    digest: str
    path: Path
    size: int

    @property
    def hexdigest(self) -> str:
        return self.digest.split(":", 1)[1]

    def to_mapping(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "path": str(self.path),
            "size": self.size,
        }

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())


@dataclass(frozen=True, slots=True)
class CacheScan:
    """The result of scanning the content-addressed object directory."""

    entries: tuple[CacheEntry, ...]
    corrupt: tuple[tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.corrupt

    def to_mapping(self) -> dict[str, Any]:
        return {
            "corrupt": [
                {"digest": digest, "actual": actual}
                for digest, actual in self.corrupt
            ],
            "entries": [entry.to_mapping() for entry in self.entries],
            "ok": self.ok,
        }

    def to_json(self) -> str:
        return canonical_json(self.to_mapping())


class AtomicCacheWriter:
    """Stage bytes under the cache root and publish only after digest verification."""

    def __init__(
        self,
        cache: "ContentAddressedCache",
        expected_digest: str | None,
    ) -> None:
        self.cache = cache
        cache.ensure()
        if expected_digest is None:
            self.expected_digest: str | None = None
        else:
            self.expected_digest, _ = _normalize_digest(
                expected_digest,
                path="expected_digest",
            )
        descriptor, temporary, self._owner_pid = _create_staging_file(cache.staging_dir)
        self._temporary = Path(temporary)
        self._handle = os.fdopen(descriptor, "wb")
        self._hasher = hashlib.sha256()
        self._size = 0
        self._committed = False
        self._closed = False

    @property
    def temporary_path(self) -> Path:
        return self._temporary

    @property
    def size(self) -> int:
        return self._size

    @property
    def digest(self) -> str:
        return "sha256:" + self._hasher.hexdigest()

    def _ensure_open(self) -> None:
        if self._closed:
            raise CacheError(
                "cache staging writer is already closed",
                code="cache_writer_closed",
            )
        if self._committed:
            raise CacheError(
                "cache staging writer is already committed",
                code="cache_writer_closed",
            )

    def write(self, data: bytes | bytearray | memoryview) -> int:
        self._ensure_open()
        raw = bytes(data)
        written = self._handle.write(raw)
        self._hasher.update(raw)
        self._size += written
        return written

    def writelines(self, values: Iterable[bytes | bytearray | memoryview]) -> None:
        for value in values:
            self.write(value)

    def _discard_staging(self) -> None:
        # The parent may still need this path after the child unwinds a commit.
        if os.getpid() != self._owner_pid:
            return
        try:
            self._temporary.unlink()
        except FileNotFoundError:
            pass

    def _verify_staging(self, writer_stat: os.stat_result) -> tuple[str, int]:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self._temporary, flags)
        except OSError as error:
            self._discard_staging()
            raise ArtifactDigestMismatchError(
                f"unable to verify staged artifact: {error}",
                path="temporary_path",
                code="artifact_digest_mismatch",
            ) from error
        try:
            staged_stat = os.fstat(descriptor)
            if (
                staged_stat.st_dev,
                staged_stat.st_ino,
            ) != (
                writer_stat.st_dev,
                writer_stat.st_ino,
            ):
                raise ArtifactDigestMismatchError(
                    "staged artifact was replaced after it was written",
                    path="temporary_path",
                    code="artifact_digest_mismatch",
                )
            actual_hex, size = _hash_descriptor(descriptor)
        finally:
            os.close(descriptor)
        return actual_hex, size

    def commit(self) -> CacheEntry:
        if self._committed:
            assert self.expected_digest is not None
            return self.cache.verify(self.expected_digest)
        if self._closed:
            raise CacheError(
                "cache staging writer is already closed",
                code="cache_writer_closed",
            )
        self._handle.flush()
        os.fsync(self._handle.fileno())
        writer_stat = os.fstat(self._handle.fileno())
        self._handle.close()
        self._closed = True

        expected = self.expected_digest or "sha256:" + self._hasher.hexdigest()
        self.expected_digest = expected
        try:
            actual_hex, _ = self._verify_staging(writer_stat)
        except ArtifactDigestMismatchError:
            self._discard_staging()
            raise
        actual = "sha256:" + actual_hex
        if actual != expected:
            self._discard_staging()
            raise ArtifactDigestMismatchError(
                f"staged artifact digest {actual} does not match {expected}",
                path="expected_digest",
                code="artifact_digest_mismatch",
            )
        target = self.cache.object_path(actual)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _publication_lock(target):
                entry = self._publish(actual, target)
        except OSError as error:
            self._discard_staging()
            raise CacheError(
                f"unable to commit cache object: {error}",
                path=str(target),
                code="cache_write_error",
            ) from error
        self._committed = True
        return entry

    def _publish(self, digest: str, target: Path) -> CacheEntry:
        if target.is_file():
            try:
                existing = self.cache.verify(digest)
            except CacheCorruptError:
                pass
            else:
                self._discard_staging()
                return existing
        os.replace(self._temporary, target)
        _fsync_directory(target.parent)
        try:
            return self.cache.verify(digest)
        except (CacheError, OSError) as error:
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            message = error.message if isinstance(error, CacheError) else str(error)
            raise ArtifactDigestMismatchError(
                f"published artifact failed verification: {message}",
                path=str(target),
                code="artifact_digest_mismatch",
            ) from error

    def abort(self) -> None:
        if not self._closed:
            try:
                self._handle.close()
            except OSError:
                pass
            self._closed = True
        if not self._committed:
            self._discard_staging()

    def __enter__(self) -> "AtomicCacheWriter":
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if exc_type is not None:
            self.abort()
            return False
        try:
            self.commit()
        except BaseException:
            self.abort()
            raise
        return False


class ContentAddressedCache:
    """A ``sha256/<hex>`` object store rooted at a caller-selected directory."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    @property
    def objects_dir(self) -> Path:
        return self.root / CACHE_LAYOUT

    @property
    def staging_dir(self) -> Path:
        return self.root / ".staging"

    def ensure(self) -> "ContentAddressedCache":
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        return self

    def object_path(self, digest: str) -> Path:
        _, hexdigest = _normalize_digest(digest)
        return self.objects_dir / hexdigest

    path_for = object_path

    def __contains__(self, digest: object) -> bool:
        if not isinstance(digest, str):
            return False
        try:
            return self.object_path(digest).is_file()
        except ValidationError:
            return False

    def has(self, digest: str) -> bool:
        return digest in self

    def verify(self, digest: str) -> CacheEntry:
        normalized, _ = _normalize_digest(digest)
        path = self.object_path(normalized)
        if not path.is_file():
            raise CacheMissingError(
                f"artifact {normalized} is missing from the cache",
                path=str(path),
                code="cache_missing",
            )
        actual_hex, size = _hash_path(path)
        actual = "sha256:" + actual_hex
        if actual != normalized:
            raise CacheCorruptError(
                f"artifact {normalized} is corrupt; actual digest is {actual}",
                path=str(path),
                code="cache_corrupt",
            )
        return CacheEntry(digest=normalized, path=path, size=size)

    def read(self, digest: str) -> bytes:
        normalized, _ = _normalize_digest(digest)
        path = self.object_path(normalized)
        try:
            data = path.read_bytes()
        except FileNotFoundError as error:
            raise CacheMissingError(
                f"artifact {normalized} is missing from the cache",
                path=str(path),
                code="cache_missing",
            ) from error
        actual = sha256_bytes(data)
        if actual != normalized:
            raise CacheCorruptError(
                f"artifact {normalized} is corrupt; actual digest is {actual}",
                path=str(path),
                code="cache_corrupt",
            )
        return data

    def atomic_writer(self, expected_digest: str | None = None) -> AtomicCacheWriter:
        return AtomicCacheWriter(self, expected_digest)

    stage = atomic_writer
    stage_fetch = atomic_writer

    def store_bytes(
        self,
        data: bytes | bytearray | memoryview,
        expected_digest: str | None = None,
    ) -> CacheEntry:
        raw = bytes(data)
        actual = sha256_bytes(raw)
        expected = actual if expected_digest is None else _normalize_digest(
            expected_digest,
            path="expected_digest",
        )[0]
        if actual != expected:
            raise ArtifactDigestMismatchError(
                f"artifact digest {actual} does not match {expected}",
                path="expected_digest",
                code="artifact_digest_mismatch",
            )
        with self.atomic_writer(expected) as writer:
            writer.write(raw)
        return self.verify(expected)

    put = store_bytes
    put_bytes = store_bytes

    def store_file(
        self,
        path: str | os.PathLike[str],
        expected_digest: str | None = None,
    ) -> CacheEntry:
        source = Path(path)
        actual_hex, _ = _hash_path(source)
        actual = "sha256:" + actual_hex
        expected = actual if expected_digest is None else _normalize_digest(
            expected_digest,
            path="expected_digest",
        )[0]
        if actual != expected:
            raise ArtifactDigestMismatchError(
                f"artifact digest {actual} does not match {expected}",
                path="expected_digest",
                code="artifact_digest_mismatch",
            )
        with self.atomic_writer(expected) as writer, source.open("rb") as handle:
            while True:
                chunk = handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                writer.write(chunk)
        return self.verify(expected)

    import_file = store_file
    store_path = store_file

    def require(self, digest: str) -> Path:
        return self.verify(digest).path

    def verify_artifacts(
        self,
        digests: Iterable[str],
    ) -> tuple[CacheEntry, ...]:
        return tuple(self.verify(digest) for digest in sorted(set(digests)))

    def iter_entries(self) -> Iterator[CacheEntry]:
        if not self.objects_dir.is_dir():
            return
        for path in sorted(self.objects_dir.iterdir(), key=lambda item: item.name):
            if path.is_file() and _OBJECT_NAME_RE.fullmatch(path.name):
                digest = "sha256:" + path.name
                yield CacheEntry(
                    digest=digest,
                    path=path,
                    size=path.stat().st_size,
                )

    def list_entries(self, *, verify: bool = False) -> tuple[CacheEntry, ...]:
        entries = tuple(self.iter_entries())
        if verify:
            return tuple(self.verify(entry.digest) for entry in entries)
        return entries

    def verify_all(self) -> tuple[CacheEntry, ...]:
        return tuple(
            self.verify(entry.digest)
            for entry in self.iter_entries()
        )

    def scan(self) -> CacheScan:
        entries: list[CacheEntry] = []
        corrupt: list[tuple[str, str]] = []
        for entry in self.iter_entries():
            try:
                entries.append(self.verify(entry.digest))
            except CacheCorruptError as error:
                actual = error.message.rsplit("actual digest is ", 1)[-1]
                corrupt.append((entry.digest, actual))
        return CacheScan(
            entries=tuple(entries),
            corrupt=tuple(corrupt),
        )

    def staging_files(self) -> tuple[Path, ...]:
        if not self.staging_dir.is_dir():
            return ()
        return tuple(
            sorted(
                (
                    path
                    for path in self.staging_dir.iterdir()
                    if path.is_file() and path.name.startswith(".fetch-")
                ),
                key=lambda item: item.name,
            )
        )

    def clear_staging(self) -> int:
        removed = 0
        for path in self.staging_files():
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed += 1
        return removed


RegistryCache = ContentAddressedCache
ArtifactCache = ContentAddressedCache
Cache = ContentAddressedCache
CacheWriter = AtomicCacheWriter


__all__ = [
    "ArtifactCache",
    "AtomicCacheWriter",
    "CACHE_LAYOUT",
    "Cache",
    "CacheEntry",
    "CacheScan",
    "CacheWriter",
    "ContentAddressedCache",
    "RegistryCache",
]
