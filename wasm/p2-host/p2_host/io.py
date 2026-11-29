"""WASI streams, pollables, and opaque I/O errors."""

from dataclasses import dataclass
from time import monotonic_ns

from .core import Cancelled, Case, Trap, err, ok


CHUNK = 65536
INPUT = "input-stream"
OUTPUT = "output-stream"
POLLABLE = "pollable"
ERROR = "error"


class IoFailure(Exception):
    def __init__(self, code, domain=None):
        super().__init__(code)
        self.code = code
        self.domain = domain


class EndOfStream(Exception):
    pass


@dataclass
class Input:
    """read returns bytes, raises EndOfStream at EOF, and may return b'' while waiting."""

    read: object
    ready: object = lambda: True


@dataclass
class Output:
    """Byte sink whose capacity and flush readiness can change."""

    write: object
    capacity: object = lambda: CHUNK
    flush: object = lambda: None
    ready: object = lambda: True
    permit: int = 0


def bytes_input(data):
    position = 0

    def read(length):
        nonlocal position
        if position == len(data):
            raise EndOfStream()
        chunk = data[position:position + length]
        position += len(chunk)
        return chunk

    return Input(read)


@dataclass
class Pollable:
    ready: object
    deadline: int | None = None


class Io:
    def __init__(self, host):
        self.table = host.resources
        self.wakeup = host.wakeup

    def input(self, source, **ownership):
        return self.table.add(INPUT, source, **ownership)

    def output(self, sink, **ownership):
        return self.table.add(OUTPUT, sink, **ownership)

    def subscribe(self, ready, *, parent=None, deadline=None):
        return self.table.add(POLLABLE, Pollable(ready, deadline), parent=parent)

    def timer(self, deadline):
        return self.subscribe(lambda: monotonic_ns() >= deadline, deadline=deadline)

    def ready(self, handle):
        pollable = self.table.get(handle, POLLABLE)
        if self.wakeup.cancelled:
            raise Cancelled()
        return pollable.ready()

    def block(self, handle):
        pollable = self.table.get(handle, POLLABLE)
        self.wakeup.wait(pollable.ready, pollable.deadline)

    def error_debug_string(self, handle):
        return str(self.table.get(handle, ERROR))

    def error_code(self, handle, domain):
        failure = self.table.get(handle, ERROR)
        return failure.code if failure.domain == domain else None

    def _operation(self, action):
        try:
            if self.wakeup.cancelled:
                raise Cancelled()
            return ok(action())
        except EndOfStream:
            return err(Case("closed"))
        except (IoFailure, Cancelled) as failure:
            return self._failed(failure)
        except OSError as failure:
            return self._failed(IoFailure(f"io-error:{failure.errno}"))

    def _failed(self, failure):
        handle = self.table.add(ERROR, failure)
        return err(Case("last-operation-failed", handle))

    def read(self, handle, length, *, blocking=False, skip=False):
        source = self.table.get(handle, INPUT)

        def read():
            if not length:
                return 0 if skip else b""
            while True:
                if blocking:
                    self.wakeup.wait(source.ready)
                data = source.read(min(length, CHUNK))
                if data or not blocking:
                    return len(data) if skip else data

        return self._operation(read)

    def subscribe_input(self, handle):
        return self.subscribe(self.table.get(handle, INPUT).ready, parent=handle)

    def subscribe_output(self, handle):
        return self.subscribe(self.table.get(handle, OUTPUT).ready, parent=handle)

    def _capacity(self, sink):
        sink.permit = min(CHUNK, sink.capacity())
        return sink.permit

    def check_write(self, handle):
        sink = self.table.get(handle, OUTPUT)
        return self._operation(lambda: self._capacity(sink))

    def write(self, handle, data):
        sink = self.table.get(handle, OUTPUT)

        def write():
            if len(data) > sink.permit:
                raise Trap("write-exceeds-permit")
            sink.permit = 0
            sink.write(data)

        return self._operation(write)

    def flush(self, handle, *, blocking=False):
        sink = self.table.get(handle, OUTPUT)

        def flush():
            sink.permit = 0
            sink.flush()
            if blocking:
                self.wakeup.wait(sink.ready)

        return self._operation(flush)

    def write_and_flush(self, handle, data):
        sink = self.table.get(handle, OUTPUT)

        def write_and_flush():
            sink.permit = 0
            offset = 0
            while offset < len(data):
                self.wakeup.wait(sink.ready)
                size = min(sink.capacity(), CHUNK, len(data) - offset)
                if size:
                    sink.write(data[offset:offset + size])
                    offset += size
            sink.flush()
            self.wakeup.wait(sink.ready)

        return self._operation(write_and_flush)

    def splice(self, destination, source, length):
        sink = self.table.get(destination, OUTPUT)
        source = self.table.get(source, INPUT)

        def splice():
            sink.permit = 0
            size = min(sink.capacity(), length, CHUNK)
            if not size:
                return 0
            data = source.read(size)
            sink.write(data)
            return len(data)

        return self._operation(splice)
