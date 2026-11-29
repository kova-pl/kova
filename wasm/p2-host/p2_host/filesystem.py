"""WASI descriptors over explicitly mounted, rooted virtual file capabilities."""

from dataclasses import dataclass, field
from functools import wraps
from hashlib import blake2b
from threading import RLock
from time import time_ns

from .clocks import datetime
from .core import Trap, err, ok
from .io import CHUNK, INPUT, OUTPUT, EndOfStream, Input, IoFailure, Output


DESCRIPTOR = "descriptor"
DIRECTORY = "directory-entry-stream"


class FsFailure(IoFailure):
    def __init__(self, code):
        super().__init__(code, "filesystem")


def components(path):
    # Match PathView.posix component handling while rejecting parent traversal
    # at resolution time, as required by the rooted Fs capability.
    if len(path.encode("utf-8")) > 4096:
        raise FsFailure("name-too-long")
    if path.startswith("/") or ".." in path.split("/"):
        raise FsFailure("not-permitted")
    if any(char in path for char in ("\0", "\\", "*")):
        raise FsFailure("invalid")
    return tuple(part for part in path.split("/") if part not in ("", "."))


@dataclass
class Node:
    data: bytearray | None = None
    changed: int = field(default_factory=time_ns)
    accessed: int = field(default_factory=time_ns)
    revision: int = 0

    @property
    def kind(self):
        return "directory" if self.data is None else "regular-file"

    def touch(self):
        self.changed = time_ns()
        self.revision += 1


class Root:
    """An independent tree of directories and regular files.

    The embedder supplies relative names with bytes for files or None for
    empty directories. There are no alternate names, links, or nested mounts.
    """

    def __init__(self, entries=None, *, max_bytes=16 * 1024 * 1024, max_entries=4096):
        if max_bytes < 0 or max_entries < 1:
            raise ValueError("invalid root limits")
        self.lock = RLock()
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.used_bytes = 0
        self.nodes = {(): Node()}
        for path, data in (entries or {}).items():
            parts = components(path)
            if not parts or "/".join(parts) != path:
                raise ValueError("root entry names must be canonical relative paths")
            for i in range(1, len(parts)):
                prefix = parts[:i]
                if prefix not in self.nodes:
                    self.add(prefix, None)
                self.directory(prefix)
            existing = self.nodes.get(parts)
            if existing is not None:
                if data is not None or existing.data is not None:
                    raise FsFailure("exist")
            else:
                self.add(parts, data)

    def add(self, parts, data):
        if len(self.nodes) >= self.max_entries:
            raise FsFailure("insufficient-space")
        if data is not None:
            self.reserve(len(data))
            data = bytearray(data)
        self.nodes[parts] = node = Node(data)
        self.nodes[parts[:-1]].touch()
        return node

    def reserve(self, delta):
        if self.used_bytes + delta > self.max_bytes:
            raise FsFailure("insufficient-space")
        self.used_bytes += delta

    def directory(self, parts):
        node = self.nodes.get(parts)
        if node is None:
            raise FsFailure("no-entry")
        if node.data is not None:
            raise FsFailure("not-directory")
        return node

    def resize(self, node, size):
        delta = size - len(node.data)
        self.reserve(delta)
        if delta > 0:
            node.data.extend(bytes(delta))
        else:
            del node.data[size:]
        node.touch()


@dataclass(frozen=True)
class Preopen:
    path: str
    root: Root
    writable: bool = False

    def __post_init__(self):
        if not self.path.startswith("/") or "/" + "/".join(components(self.path[1:])) != self.path:
            raise ValueError("preopen path must be a canonical absolute POSIX path")


@dataclass(frozen=True)
class Descriptor:
    mount: Preopen
    path: tuple
    node: Node
    flags: frozenset

    @property
    def root(self):
        return self.mount.root

    def scoped_path(self, path):
        return self.mount.path.rstrip("/") + "/" + "/".join(path) if path else self.mount.path


def fs_result(method):
    @wraps(method)
    def call(self, *args):
        if self.host.wakeup.cancelled:
            return err("interrupted")
        try:
            return ok(method(self, *args))
        except FsFailure as failure:
            return err(failure.code)
        except Trap as failure:
            if failure.code != "resource-limit":
                raise
            return err("insufficient-space")

    return call


class Filesystem:
    def __init__(self, host, preopens, handle_limit):
        if not isinstance(handle_limit, int) or handle_limit < 1:
            raise ValueError("invalid filesystem handle limit")
        self.host = host
        self.table = host.resources
        self.handle_limit = handle_limit
        self.live_handles = 0
        self.preopens = tuple(preopens)
        paths = {mount.path for mount in self.preopens}
        if len(paths) != len(self.preopens):
            raise ValueError("duplicate preopen path")
        if len({mount.root for mount in self.preopens}) != len(self.preopens):
            raise ValueError("a root cannot be mounted under multiple authority paths")

    def _check_capacity(self, count=1):
        if self.live_handles + count > self.handle_limit:
            raise Trap("resource-limit")
        self.table.check_capacity(count)

    def _add_handle(self, kind, value):
        handle = self.table.add(kind, value, release=self._release_handle)
        self.live_handles += 1
        return handle

    def _release_handle(self):
        self.live_handles -= 1

    def directories(self):
        descriptors = []
        for mount in self.preopens:
            flags = set()
            if self.host.permits("fs", "read", "path", mount.path):
                flags.add("read")
            if mount.writable and self.host.permits("fs", "write", "path", mount.path):
                flags.add("mutate-directory")
            if flags:
                descriptors.append(Descriptor(mount, (), mount.root.nodes[()], frozenset(flags)))
        self._check_capacity(len(descriptors))
        return [(self._add_handle(DESCRIPTOR, desc), desc.mount.path) for desc in descriptors]

    def _descriptor(self, handle):
        return self.table.get(handle, DESCRIPTOR)

    def _allows(self, desc, action, path):
        return self.host.permits("fs", action, "path", desc.scoped_path(path))

    @fs_result
    def open_at(self, handle, path_flags, path, open_flags, flags):
        base = self._descriptor(handle)
        if not path:
            raise FsFailure("invalid")
        parts = components(path)
        target = base.path + parts
        create = "create" in open_flags
        exclusive = "exclusive" in open_flags
        truncate = "truncate" in open_flags
        directory = "directory" in open_flags or path.endswith("/")
        write = "write" in flags
        mutate = "mutate-directory" in flags
        changes = write or mutate or create or truncate
        read = "read" in flags or not changes
        if (exclusive and not create) or ((truncate or create) and not write) or (
            directory and (truncate or create)
        ):
            raise FsFailure("invalid")
        if changes and "mutate-directory" not in base.flags:
            raise FsFailure("read-only")
        if (read and not self._allows(base, "read", target)) or (
            changes and not self._allows(base, "write", target)
        ):
            raise FsFailure("access")

        root = base.root
        with root.lock:
            root.directory(base.path)
            for depth in range(len(base.path) + 1, len(target)):
                root.directory(target[:depth])
            node = root.nodes.get(target)
            if node is None:
                if not create:
                    raise FsFailure("no-entry")
                if mutate:
                    raise FsFailure("not-directory")
            elif exclusive:
                raise FsFailure("exist")
            elif node.data is None:
                if write:
                    raise FsFailure("is-directory")
            elif directory or mutate:
                raise FsFailure("not-directory")
            self._check_capacity()
            if node is None:
                node = root.add(target, b"")
            if truncate:
                root.resize(node, 0)
            return self._add_handle(DESCRIPTOR, Descriptor(base.mount, target, node, frozenset(flags)))

    @staticmethod
    def _file(desc, right):
        if desc.node.data is None:
            raise FsFailure("is-directory")
        if right not in desc.flags:
            raise FsFailure("bad-descriptor")
        return desc.node

    def _read(self, desc, offset, length):
        node = self._file(desc, "read")
        with desc.root.lock:
            data = bytes(node.data[offset:offset + min(length, CHUNK)])
            node.accessed = time_ns()
            return data, offset + len(data) >= len(node.data)

    @fs_result
    def read(self, handle, offset, length):
        return self._read(self._descriptor(handle), offset, length)

    def _write(self, desc, offset, contents):
        node = self._file(desc, "write")
        with desc.root.lock:
            if not contents:
                return 0
            if offset is None:
                offset = len(node.data)
            end = offset + len(contents)
            if end > len(node.data):
                desc.root.resize(node, end)
            else:
                node.touch()
            node.data[offset:end] = contents
            return len(contents)

    @fs_result
    def write(self, handle, offset, contents):
        return self._write(self._descriptor(handle), offset, contents)

    @fs_result
    def set_size(self, handle, size):
        desc = self._descriptor(handle)
        node = self._file(desc, "write")
        with desc.root.lock:
            desc.root.resize(node, size)

    @fs_result
    def read_via_stream(self, handle, offset):
        desc = self._descriptor(handle)
        self._file(desc, "read")
        self._check_capacity()

        def read(length):
            nonlocal offset
            data, eof = self._read(desc, offset, length)
            if not data and eof:
                raise EndOfStream()
            offset += len(data)
            return data

        return self._add_handle(INPUT, Input(read))

    def _output(self, handle, offset):
        desc = self._descriptor(handle)
        self._file(desc, "write")
        self._check_capacity()

        def write(contents):
            nonlocal offset
            written = self._write(desc, offset, contents)
            if offset is not None:
                offset += written

        return self._add_handle(OUTPUT, Output(write))

    @fs_result
    def write_via_stream(self, handle, offset):
        return self._output(handle, offset)

    @fs_result
    def append_via_stream(self, handle):
        return self._output(handle, None)

    @fs_result
    def advise(self, handle, offset, length, advice):
        if self._descriptor(handle).node.data is None:
            raise FsFailure("is-directory")

    @fs_result
    def sync(self, handle):
        self._descriptor(handle)

    @fs_result
    def get_flags(self, handle):
        return set(self._descriptor(handle).flags)

    @fs_result
    def get_type(self, handle):
        return self._descriptor(handle).node.kind

    def _require_metadata(self, desc):
        if not self._allows(desc, "read", desc.path):
            raise FsFailure("access")

    @fs_result
    def stat(self, handle):
        desc = self._descriptor(handle)
        self._require_metadata(desc)
        with desc.root.lock:
            node = desc.node
            return {
                "type": node.kind,
                "link-count": 1,
                "size": len(node.data) if node.data is not None else 0,
                "data-access-timestamp": datetime(node.accessed),
                "data-modification-timestamp": datetime(node.changed),
                "status-change-timestamp": datetime(node.changed),
            }

    @fs_result
    def metadata_hash(self, handle):
        desc = self._descriptor(handle)
        self._require_metadata(desc)
        with desc.root.lock:
            data = repr((desc.scoped_path(desc.path), desc.node.changed, desc.node.revision)).encode()
            return int.from_bytes(blake2b(data, digest_size=8).digest(), "little")

    def is_same_object(self, first, second):
        return self._descriptor(first).node is self._descriptor(second).node

    @fs_result
    def read_directory(self, handle):
        desc = self._descriptor(handle)
        if desc.node.data is not None:
            raise FsFailure("not-directory")
        if "read" not in desc.flags:
            raise FsFailure("access")
        self._check_capacity()
        with desc.root.lock:
            snapshot = [
                {"type": node.kind, "name": path[-1]}
                for path, node in sorted(desc.root.nodes.items())
                if path and path[:-1] == desc.path and self._allows(desc, "read", path)
            ]
        return self._add_handle(DIRECTORY, iter(snapshot))

    @fs_result
    def read_directory_entry(self, handle):
        return next(self.table.get(handle, DIRECTORY), None)

    def error_code(self, error):
        return self.host.io.error_code(error, "filesystem")
