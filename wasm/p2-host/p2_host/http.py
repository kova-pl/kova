"""WASI HTTP resources and host-brokered ingress and egress."""

from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field, replace
from ipaddress import ip_address
import logging
import re
from threading import Condition, Lock, Thread
from time import monotonic_ns

from .core import Cancelled, Case, Trap, err, ok
from .io import ERROR, IoFailure, Output, bytes_input


FIELDS = "fields"
IN_REQUEST = "incoming-request"
OUT_REQUEST = "outgoing-request"
IN_RESPONSE = "incoming-response"
OUT_RESPONSE = "outgoing-response"
IN_BODY = "incoming-body"
OUT_BODY = "outgoing-body"
OUTPARAM = "response-outparam"
OPTIONS = "request-options"
RESPONSE_FUTURE = "future-incoming-response"
TRAILERS_FUTURE = "future-trailers"

TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
PATH = re.compile(r"/(?:[!$&'()*+,;=:@/?~._0-9A-Za-z-]|%[0-9a-fA-F]{2})*")
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DNS_NAME = re.compile(rf"{LABEL}(?:\.{LABEL})*")
AUTHORITY = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([^:\[\]]+))(?::([0-9]{1,5}))?")
FORBIDDEN = frozenset(("connection", "host", "keep-alive", "proxy-connection", "te",
                       "transfer-encoding", "upgrade"))
TERMINATED = Case("connection-terminated")
TIMEOUT = Case("HTTP-response-timeout")
BODY_SIZE = "HTTP-request-body-size"
INCOMPLETE = Case("HTTP-response-incomplete")


def _cancel_transfer(transfer):
    try:
        transfer.cancel()
    except Exception:
        logging.getLogger(__name__).exception("HTTP broker cancellation failed")


def host_name(host):
    if "%" in host:
        raise ValueError("unexpected zone identifier")
    try:
        return str(ip_address(host))
    except ValueError:
        host = host.lower()
        if len(host) > 253 or not DNS_NAME.fullmatch(host):
            raise ValueError("invalid hostname")
        return host


def parse_authority(authority, default_port):
    match = AUTHORITY.fullmatch(authority)
    if match is None:
        raise ValueError("invalid authority")
    address, name, port = match.groups()
    if address is not None and ip_address(address).version != 6:
        raise ValueError("brackets require an IPv6 address")
    port = int(port) if port is not None else default_port
    if not 1 <= port <= 65535:
        raise ValueError("invalid port")
    return host_name(address or name), port


def valid_value(value):
    return all(byte == 9 or 32 <= byte < 127 or byte >= 128 for byte in value)


def fields_fit(entries):
    return len(entries) <= 256 and sum(len(name) + len(value) for name, value in entries) <= 65536


class HttpFailure(IoFailure):
    def __init__(self, code):
        super().__init__(code.tag, "http")
        self.variant = code


def validate_outgoing_fields(entries, *, trailers=False):
    forbidden = FORBIDDEN | {"content-length"} if trailers else FORBIDDEN
    if not fields_fit(entries) or any(
        name in forbidden or not TOKEN.fullmatch(name) or not valid_value(value)
        for name, value in entries
    ):
        raise HttpFailure(Case("HTTP-protocol-error"))


@dataclass
class Fields:
    entries: list
    immutable: bool = False

    def edit(self, action, name, values):
        if self.immutable:
            return err("immutable")
        if not TOKEN.fullmatch(name) or not all(valid_value(value) for value in values):
            return err("invalid-syntax")
        name = name.lower()
        if name in FORBIDDEN:
            return err("forbidden")
        entries = self.entries
        if action in ("set", "delete"):
            entries = [(key, value) for key, value in entries if key != name]
        updated = entries + [(name, bytes(value)) for value in values]
        if not fields_fit(updated):
            return err("invalid-syntax")
        self.entries = updated
        return ok()


@dataclass(frozen=True)
class Request:
    method: Case = Case("get")
    path: str | None = None
    scheme: Case | None = None
    authority: str | None = None
    headers: tuple = ()
    body: bytes = b""
    trailers: tuple | None = None


@dataclass(frozen=True)
class Response:
    status: int = 200
    headers: tuple = ()
    body: bytes = b""
    trailers: tuple | None = None


@dataclass
class RequestOptions:
    connect_timeout: int | None = None
    first_byte_timeout: int | None = None
    between_bytes_timeout: int | None = None


@dataclass(frozen=True)
class Destination:
    scheme: str
    host: str
    port: int
    # External brokers can use these before DNS and before dialing an address.
    permits_resolution: object = field(repr=False, compare=False)
    permits_address: object = field(repr=False, compare=False)


@dataclass(frozen=True)
class Transfer:
    """A broker's response Future and an idempotent cancellation callback."""

    response: Future
    cancel: object


@dataclass
class ResponseSlot:
    active: bool = True
    response: Case | None = None


@dataclass
class Message:
    value: Request | Response
    body: object = None
    claimed: bool = False


@dataclass
class BodyBuffer:
    limit: int
    length: int | None
    response: bool
    data: bytearray = field(default_factory=bytearray)
    trailers: tuple | None = None
    claimed: bool = False
    finished: bool = False
    failure: Case | None = None
    on_finish: object = None

    def write(self, contents):
        if self.failure is not None:
            raise HttpFailure(self.failure)
        if len(self.data) + len(contents) > self.limit:
            code = "HTTP-response-body-size" if self.response else BODY_SIZE
            self.failure = Case(code, self.limit)
            raise HttpFailure(self.failure)
        self.data.extend(contents)

    def finish(self, trailers, failure=None):
        self.finished = True
        self.failure = self.failure or failure
        if self.failure is None and self.length is not None and self.length != len(self.data):
            self.failure = INCOMPLETE if self.response else Case(BODY_SIZE, len(self.data))
        self.trailers = trailers
        callback, self.on_finish = self.on_finish, None
        if callback is not None:
            callback()


@dataclass
class FutureValue:
    value: object
    claimed: bool = False

    def get(self, value):
        if self.claimed:
            return err()
        self.claimed = True
        return ok(value())


class ResponseDeadlines:
    """One deadline worker for the component's pending timed requests."""

    def __init__(self):
        self.condition = Condition()
        self.pending = set()
        self.running = False

    def add(self, pending):
        with self.condition:
            if not self.running:
                Thread(target=self._run, daemon=True).start()
                self.running = True
            self.pending.add(pending)
            self.condition.notify()

    def discard(self, pending):
        with self.condition:
            self.pending.discard(pending)
            self.condition.notify()

    def _run(self):
        while True:
            with self.condition:
                if not self.pending:
                    self.running = False
                    return
                pending = min(self.pending, key=lambda item: item.deadline)
                delay = pending.deadline - monotonic_ns()
                if delay > 0:
                    self.condition.wait(min(86400, delay / 1e9))
                    continue
                self.pending.remove(pending)
            try:
                pending.expire()
            except Exception:
                logging.getLogger(__name__).exception("HTTP broker cancellation failed")


class Pending:
    """Serializes a broker completion, timeout and cancellation."""

    def __init__(self, wakeup, deadlines, timeout):
        self.wakeup = wakeup
        self.deadlines = deadlines
        self.lock = Lock()
        self.deadline = monotonic_ns() + timeout if timeout is not None else None
        self.value = None
        self.transfer = None

    def watch(self):
        self.wakeup.on_cancel(self.cancel)
        with self.lock:
            if self.deadline is not None and self.value is None:
                self.deadlines.add(self)

    def _overdue(self):
        return self.deadline is not None and monotonic_ns() >= self.deadline

    def complete(self, result, *, abort=False, defer_cancel=False):
        worker_error = None
        with self.lock:
            if self.value is not None:
                return
            if self._overdue():
                result, abort = err(TIMEOUT), True
            self.value = result
            transfer, self.transfer = self.transfer, None
            if abort and defer_cancel and transfer is not None:
                # Claim the transfer before startup and restore it atomically on failure.
                try:
                    Thread(target=_cancel_transfer, args=(transfer,), daemon=True).start()
                except Exception as failure:
                    self.transfer = transfer
                    worker_error = failure
                transfer = None
        if self.deadline is not None:
            self.deadlines.discard(self)
        self.wakeup.notify()
        if worker_error is not None:
            logging.getLogger(__name__).error("HTTP broker cancellation worker failed", exc_info=worker_error)
            return
        self.wakeup.remove_on_cancel(self.cancel)
        if transfer is not None and abort:
            transfer.cancel()

    def cancel(self):
        self.complete(err(TERMINATED), abort=True)
        with self.lock:
            transfer, self.transfer = self.transfer, None
        self.wakeup.remove_on_cancel(self.cancel)
        if transfer is not None:
            _cancel_transfer(transfer)

    def expire(self):
        self.complete(err(TIMEOUT), abort=True)

    def _receive(self, response):
        try:
            result = ok(response.result())
        except HttpFailure as failure:
            result = err(failure.variant)
        except (OSError, CancelledError):
            result = err(TERMINATED)
        except Exception:
            result = err(Case("internal-error"))
        self.complete(result, defer_cancel=True)

    def start(self, start):
        if self.ready():
            return
        try:
            transfer = start()
        except HttpFailure as failure:
            self.complete(err(failure.variant))
            return
        except OSError:
            self.complete(err(Case("destination-unavailable")))
            return
        except Exception:
            self.complete(err(Case("internal-error")))
            return
        with self.lock:
            aborted = self.value is not None
            if not aborted:
                self.transfer = transfer
        if aborted:
            transfer.cancel()
        else:
            transfer.response.add_done_callback(self._receive)

    def ready(self):
        if self._overdue():
            self.expire()
        with self.lock:
            return self.value is not None


class Http:
    def __init__(self, host, transport, body_limit):
        if body_limit < 0:
            raise ValueError("invalid HTTP body limit")
        self.host = host
        self.table = host.resources
        self.transport = transport
        self.body_limit = body_limit
        self.deadlines = ResponseDeadlines()
        self.active_ingress = False

    def fields(self, entries=(), *, parent=None, immutable=False):
        values = [(name.lower(), bytes(value)) for name, value in entries]
        return self.table.add(FIELDS, Fields(values, immutable), parent=parent)

    def fields_get(self, handle, name):
        name = name.lower()
        return [value for key, value in self.table.get(handle, FIELDS).entries if key == name]

    def fields_has(self, handle, name):
        return bool(self.fields_get(handle, name))

    def fields_entries(self, handle):
        return list(self.table.get(handle, FIELDS).entries)

    def fields_edit(self, action, handle, name, values=()):
        return self.table.get(handle, FIELDS).edit(action, name, values)

    def fields_append(self, handle, name, value):
        return self.fields_edit("append", handle, name, [value])

    def fields_clone(self, handle):
        return self.fields(self.fields_entries(handle))

    def _take_fields(self, handle):
        return tuple(self.table.take(handle, FIELDS).value.entries)

    def _content_length(self, headers):
        lengths = [value for name, value in headers if name == "content-length"]
        if not lengths:
            return None
        if len(lengths) != 1 or len(lengths[0]) > 20 or not lengths[0].isdigit():
            raise HttpFailure(Case("HTTP-protocol-error"))
        return int(lengths[0])

    def request(self, headers):
        return self.table.add(OUT_REQUEST, Message(Request(headers=self._take_fields(headers))))

    def response(self, headers, status):
        headers = self._take_fields(headers)
        if not 100 <= status <= 599:
            raise Trap("invalid-http-status")
        return self.table.add(OUT_RESPONSE, Message(Response(status=status, headers=headers)))

    def message_get(self, attribute, handle):
        return getattr(self.table.get(handle).value, attribute)

    def message_headers(self, handle):
        return self.fields(self.message_get("headers", handle), parent=handle, immutable=True)

    def message_set(self, attribute, handle, value):
        if attribute == "status":
            valid = 100 <= value <= 599
        elif value is None:
            valid = True
        elif attribute == "method":
            valid = value.tag != "other" or bool(TOKEN.fullmatch(value.value))
        elif attribute == "scheme":
            valid = value.tag != "other" or bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9+.-]*", value.value))
        elif attribute == "path":
            valid = value == "*" or bool(PATH.fullmatch(value))
        else:
            try:
                parse_authority(value, 80)
            except ValueError:
                return err()
            valid = True
        if not valid:
            return err()
        message = self.table.get(handle)
        message.value = replace(message.value, **{attribute: value})
        return ok()

    def outgoing_body(self, handle):
        message = self.table.get(handle)
        if message.claimed:
            return err()
        message.claimed = True
        value = message.value
        try:
            length = self._content_length(value.headers)
            failure = None
        except HttpFailure as invalid:
            length, failure = None, invalid.variant
        message.body = body = BodyBuffer(self.body_limit, length, isinstance(value, Response), failure=failure)
        return ok(self.table.add(OUT_BODY, body, release=lambda: body.finish(None, TERMINATED)))

    def outgoing_stream(self, handle):
        body = self.table.get(handle, OUT_BODY)
        if body.claimed:
            return err()
        body.claimed = True
        return ok(self.host.io.output(Output(body.write), parent=handle))

    def finish_outgoing_body(self, handle, trailers):
        body = self.table.take(handle, OUT_BODY).value
        trailers = None if trailers is None else self._take_fields(trailers)
        if trailers is not None:
            try:
                validate_outgoing_fields(trailers, trailers=True)
            except HttpFailure as failure:
                body.failure = failure.variant
        if self.host.wakeup.cancelled:
            body.failure = TERMINATED
        body.finish(trailers)
        return ok() if body.failure is None else err(body.failure)

    def incoming_body(self, handle):
        message = self.table.get(handle)
        if message.claimed:
            return err()
        message.claimed = True
        return ok(self.table.add(IN_BODY, Message(message.value)))

    def incoming_stream(self, handle):
        body = self.table.get(handle, IN_BODY)
        if body.claimed:
            return err()
        body.claimed = True
        return ok(self.host.io.input(bytes_input(body.value.body), parent=handle))

    def finish_incoming_body(self, handle):
        body = self.table.take(handle, IN_BODY).value
        return self.table.add(TRAILERS_FUTURE, FutureValue(body.value.trailers))

    def trailers_subscribe(self, handle):
        self.table.get(handle, TRAILERS_FUTURE)
        return self.host.io.subscribe(lambda: True, parent=handle)

    def trailers_get(self, handle):
        future = self.table.get(handle, TRAILERS_FUTURE)

        def trailers():
            # Buffered ingress has already completed by the time finish
            # exposes its trailers, even if the component later cancels.
            value = future.value
            return ok(None if value is None else self.fields(value, immutable=True))

        return future.get(trailers)

    def options(self):
        return self.table.add(OPTIONS, RequestOptions())

    def option_get(self, attribute, handle):
        return getattr(self.table.get(handle, OPTIONS), attribute)

    def option_set(self, attribute, handle, value):
        setattr(self.table.get(handle, OPTIONS), attribute, value)
        return ok()

    def _assemble(self, message):
        value, body = message.value, message.body
        validate_outgoing_fields(value.headers)
        if body is not None:
            if body.failure is not None:
                raise HttpFailure(body.failure)
            if not body.finished:
                raise HttpFailure(INCOMPLETE)
            value = replace(value, body=bytes(body.data), trailers=body.trailers)
        length = self._content_length(value.headers)
        if length is not None and length != len(value.body):
            code = Case(BODY_SIZE, len(value.body)) if isinstance(value, Request) else INCOMPLETE
            raise HttpFailure(code)
        return value

    def outgoing_handle(self, request, options):
        message = self.table.take(request, OUT_REQUEST).value
        options = RequestOptions() if options is None else self.table.take(options, OPTIONS).value
        if self.host.wakeup.cancelled:
            return err(TERMINATED)
        request = message.value
        scheme = request.scheme.tag if request.scheme is not None else "https"
        if scheme not in ("http", "https") or request.authority is None:
            return err(Case("HTTP-request-URI-invalid"))
        try:
            name, port = parse_authority(request.authority, 443 if scheme == "https" else 80)
        except ValueError:
            return err(Case("HTTP-request-URI-invalid"))
        method = request.method
        if method.tag == "connect" or (method.tag == "other" and method.value.upper() == "CONNECT"):
            return err(Case("HTTP-request-method-invalid"))
        if request.path == "*" and method.tag != "options":
            return err(Case("HTTP-request-URI-invalid"))
        if self.transport is None or not self.host.permits("net", "connect", "host", name, port):
            return err(Case("HTTP-request-denied"))

        def permits_address(address):
            try:
                ip = str(ip_address(address))
            except ValueError:
                return False
            return "%" not in ip and self.host.permits("net", "connect", "host", ip, port)

        destination = Destination(
            scheme, name, port,
            lambda: self.host.permits("net", "resolve", "host", name),
            permits_address,
        )
        pending = Pending(self.host.wakeup, self.deadlines, options.first_byte_timeout)

        def send():
            pending.start(lambda: self.transport(destination, self._assemble(message), options))

        handle = self.table.add(RESPONSE_FUTURE, FutureValue(pending), release=pending.cancel)
        try:
            pending.watch()
        except Exception:
            self.table.drop(handle)
            raise
        if message.body is None or message.body.finished:
            try:
                send()
            except Exception:
                self.table.drop(handle)
                raise
        else:
            message.body.on_finish = send
        return ok(handle)

    def response_subscribe(self, handle):
        future = self.table.get(handle, RESPONSE_FUTURE).value
        return self.host.io.subscribe(future.ready, parent=handle, deadline=future.deadline)

    def response_get(self, handle):
        future = self.table.get(handle, RESPONSE_FUTURE)
        pending = future.value
        if not pending.ready():
            return None

        def response():
            result = pending.value
            if result.tag == "err":
                return result
            response = result.value
            if not isinstance(response, Response) or not 100 <= response.status <= 599:
                return err(Case("HTTP-protocol-error"))
            if len(response.body) > self.body_limit:
                return err(Case("HTTP-response-body-size", self.body_limit))
            return ok(self.table.add(IN_RESPONSE, Message(response)))

        return future.get(response)

    def response_set(self, outparam, response):
        slot = self.table.take(outparam, OUTPARAM).value
        if response.tag == "ok":
            response = ok(self.table.take(response.value, OUT_RESPONSE).value)
        if not slot.active:
            raise Trap("response-outparam-expired")
        slot.response = response

    def incoming_handle(self, listener, port, request, guest=None, *, resolve=None):
        if self.host.wakeup.cancelled:
            return err(TERMINATED)
        try:
            listener = host_name(listener)
        except ValueError:
            return err(Case("HTTP-request-denied"))
        if not 1 <= port <= 65535 or not self.host.permits("net", "listen", "host", listener, port):
            return err(Case("HTTP-request-denied"))
        if len(request.body) > self.body_limit:
            return err(Case(BODY_SIZE, self.body_limit))
        if self.active_ingress:
            raise Trap("incoming-handler-active")
        if resolve is not None:
            guest = resolve()
        if not callable(guest):
            raise TypeError("incoming handler must be callable")
        slot = ResponseSlot()
        owned = []
        self.active_ingress = True
        try:
            resource = self.table.add(IN_REQUEST, Message(request))
            owned.append(resource)
            outparam = self.table.add(OUTPARAM, slot)
            owned.append(outparam)
            if resolve is None:
                owned.clear()
                guest(resource, outparam)
            else:
                guest(resource, outparam, owned=owned)
        except Cancelled:
            return err(TERMINATED)
        finally:
            slot.active = False
            self.active_ingress = False
            for handle in reversed(owned):
                self.table.drop(handle)
        if self.host.wakeup.cancelled:
            return err(TERMINATED)
        if slot.response is None:
            return err(INCOMPLETE)
        if slot.response.tag == "err":
            return slot.response
        try:
            return ok(self._assemble(slot.response.value))
        except HttpFailure as failure:
            return err(failure.variant)

    def error_code(self, handle):
        failure = self.table.get(handle, ERROR)
        return failure.variant if isinstance(failure, HttpFailure) else None
