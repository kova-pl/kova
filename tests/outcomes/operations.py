"""RFC 0051 test doubles. Compare admission, progress, commit and cleanup separately."""

from dataclasses import dataclass
from enum import Enum
from typing import Generic, TypeVar, Union

T = TypeVar("T")
E = TypeVar("E")


@dataclass(frozen=True)
class Ok(Generic[T]):
    value: T


@dataclass(frozen=True)
class Err(Generic[E]):
    error: E


Result = Union[Ok[T], Err[E]]


class ShortWrite(Enum):
    TIMED_OUT = "TimedOut"


class CommitError(Enum):
    REJECTED = "rejected"
    UNCOMMITTED = "uncommitted"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Progress:
    cause: ShortWrite
    accepted: int
    unit: str = "bytes"


class Sink:
    """A local buffer with one injected timeout after the first short accept."""

    def __init__(self):
        self.buffer = bytearray()
        self.limit = 8

    def write(self, data: bytes) -> Result[int, ShortWrite]:
        if self.limit == 0:
            self.limit = None
            return Err(ShortWrite.TIMED_OUT)
        part = data[:self.limit]
        self.buffer.extend(part)
        if self.limit is not None:
            self.limit -= len(part)
        return Ok(len(part))

    def write_progress(self, data: bytes) -> Result[None, Progress]:
        offset = 0
        while offset < len(data):
            result = self.write(data[offset:])
            if isinstance(result, Err):
                return Err(Progress(result.error, offset))
            offset += result.value
        return Ok(None)

    def write_all(self, data: bytes) -> Result[None, ShortWrite]:
        result = self.write_progress(data)
        return Err(result.error.cause) if isinstance(result, Err) else result


def receipt(reply: bytes) -> Result[None, CommitError]:
    # EOF alone cannot establish which side of commit the disconnect was on.
    if reply == b"committed":
        return Ok(None)
    return Err({b"rejected": CommitError.REJECTED,
                b"aborted": CommitError.UNCOMMITTED,
                b"cancelled": CommitError.CANCELLED}.get(reply, CommitError.UNKNOWN))
