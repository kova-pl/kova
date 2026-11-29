"""Component-local resource ownership and WASI boundary state."""

from dataclasses import dataclass, field
from threading import Condition
from time import monotonic_ns

from contracts.authority.authority import Capability, Resource, authorize_capability


class Trap(Exception):
    """An invalid component operation or an interruption without a WIT result."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Cancelled(Trap):
    domain = None

    def __init__(self):
        super().__init__("cancelled")


@dataclass(frozen=True)
class Case:
    """A WIT variant, including the arms of a result."""

    tag: str
    value: object = None


def ok(value=None):
    return Case("ok", value)


def err(value=None):
    return Case("err", value)


@dataclass(frozen=True)
class Handle:
    rep: int
    kind: str
    scope: object = field(repr=False)


@dataclass
class Entry:
    handle: Handle
    value: object
    parent: Handle | None
    release: object
    children: set = field(default_factory=set)


class Resources:
    def __init__(self):
        self._entries = {}
        self._scope = object()
        self._next = 1
        self._closed = False

    def __len__(self):
        return len(self._entries)

    def check_capacity(self, count=1):
        if self._closed:
            raise Trap("component-closed")
        if self._next + count - 1 > 0xffffffff:
            raise Trap("resource-limit")

    def add(self, kind, value, *, parent=None, release=None):
        self.check_capacity()
        owner = self._entry(parent) if parent is not None else None
        handle = Handle(self._next, kind, self._scope)
        self._next += 1
        self._entries[handle.rep] = Entry(handle, value, parent, release)
        if owner is not None:
            owner.children.add(handle)
        return handle

    def from_rep(self, rep, kind):
        handle = Handle(rep, kind, self._scope)
        return self._entry(handle).handle

    def _entry(self, handle, kind=None):
        if not isinstance(handle, Handle) or handle.scope is not self._scope:
            raise Trap("invalid-resource")
        entry = self._entries.get(handle.rep)
        if entry is None or entry.handle != handle or kind not in (None, handle.kind):
            raise Trap("invalid-resource")
        return entry

    def get(self, handle, kind=None):
        return self._entry(handle, kind).value

    def take(self, handle, kind=None):
        entry = self._entry(handle, kind)
        if entry.children:
            raise Trap("resource-has-children")
        del self._entries[handle.rep]
        if entry.parent is not None:
            self._entry(entry.parent).children.remove(handle)
        return entry

    def drop(self, handle):
        entry = self.take(handle)
        if entry.release is not None:
            entry.release()

    def close(self):
        self._closed = True
        failures = []
        # An owner is always allocated before its children.
        for entry in reversed(tuple(self._entries.values())):
            try:
                self.drop(entry.handle)
            except Exception as failure:
                failures.append(failure)
        if failures:
            raise ExceptionGroup("resource teardown failed", failures)


class Wakeup:
    """Cancellation and readiness notification shared by one component."""

    def __init__(self):
        self._condition = Condition()
        self._revision = 0
        self._cancelled = False
        self._on_cancel = set()

    @property
    def cancelled(self):
        with self._condition:
            return self._cancelled

    def notify(self):
        with self._condition:
            self._revision += 1
            self._condition.notify_all()

    def on_cancel(self, callback):
        with self._condition:
            if not self._cancelled:
                self._on_cancel.add(callback)
                return
        callback()

    def remove_on_cancel(self, callback):
        with self._condition:
            self._on_cancel.discard(callback)

    def cancel(self):
        with self._condition:
            self._cancelled = True
            callbacks = tuple(self._on_cancel)
            self._on_cancel.clear()
            self.notify()
        failures = []
        for callback in callbacks:
            try:
                callback()
            except Exception as failure:
                failures.append(failure)
        if failures:
            raise ExceptionGroup("component cancellation failed", failures)

    def wait(self, ready, deadline=None):
        while True:
            with self._condition:
                revision = self._revision
                if self._cancelled:
                    raise Cancelled()
            if ready():
                return
            # The deadline can exceed the platform condition variable's range.
            delay = None if deadline is None else min(86400, max(0, deadline - monotonic_ns()) / 1e9)
            with self._condition:
                if revision == self._revision:
                    self._condition.wait(delay)


class HostState:
    def __init__(self, *, grant, manifest=None, auditor=None):
        self.resources = Resources()
        self.wakeup = Wakeup()
        self.grant = grant
        self.manifest = manifest
        self.auditor = auditor

    def permits(self, domain, action, kind, value, port=None):
        return authorize_capability(
            manifest=self.manifest,
            grant=self.grant,
            boundary="wasi",
            capability=Capability(domain, action, Resource(kind, value, port)),
            auditor=self.auditor,
        ).allowed

    def cancel(self):
        self.wakeup.cancel()

    def close(self):
        try:
            self.cancel()
        finally:
            self.resources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
