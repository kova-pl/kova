from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Lock, Thread
import unittest
from unittest.mock import patch

from support import grant, host
from p2_host.core import Cancelled, Case, Trap, err, ok
from p2_host.http import Request, Response, Transfer


AUTHORITY = {
    "net": [
        {"actions": ["connect"], "hosts": ["api.test"], "ports": [443]},
        {"actions": ["listen"], "hosts": ["127.0.0.1"], "ports": [8080]},
    ],
}
DENY = {
    "id": "api-deny", "domain": "net", "actions": ["connect"], "hosts": ["api.test"],
    "ports": [443], "reason": {"code": "explicit_denial", "message": "connection denied"},
}


class Broker:
    def __init__(self):
        self.calls = []
        self.response = Future()
        self.stopped = Event()

    def start(self, destination, request, options):
        self.calls.append((destination, request, options))
        return Transfer(self.response, self.cancel)

    def cancel(self):
        self.stopped.set()
        self.response.cancel()


class LockedBroker(Broker):
    def __init__(self):
        super().__init__()
        self.lock = Lock()

    def cancel(self):
        self.stopped.set()
        with self.lock:
            self.response.cancel()

    def finish(self, response):
        with self.lock:
            self.response.set_result(response)


class FailingCancelBroker(Broker):
    def __init__(self):
        super().__init__()
        self.on_start = None

    def start(self, destination, request, options):
        self.calls.append((destination, request, options))
        if self.on_start is not None:
            self.on_start()
        return Transfer(self.response, self.cancel)

    def cancel(self):
        self.stopped.set()
        raise RuntimeError("cancellation failed")


class HttpTests(unittest.TestCase):
    def request(self, vm, authority="api.test", headers=None):
        request = vm.http.request(vm.http.fields() if headers is None else headers)
        self.assertEqual(vm.http.message_set("authority", request, authority), ok())
        return request

    def test_outgoing_request_body_future_and_trailers(self):
        broker = Broker()
        with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
            http = vm.http
            headers = http.fields()
            self.assertEqual(http.fields_append(headers, "Host", b"wrong.test"), err("forbidden"))
            self.assertEqual(http.fields_append(headers, "X-Bad", b"bad\r\nheader"), err("invalid-syntax"))
            self.assertEqual(http.fields_append(headers, "X-Id", b"one"), ok())
            self.assertEqual(http.fields_append(headers, "x-id", b"two"), ok())
            self.assertTrue(http.fields_has(headers, "X-ID"))
            clone = http.fields_clone(headers)
            self.assertEqual(http.fields_edit("set", clone, "X-Id", [b"copy"]), ok())
            self.assertEqual(http.fields_edit("delete", clone, "x-id"), ok())
            self.assertEqual(http.fields_entries(clone), [])
            vm.resources.drop(clone)
            request = self.request(vm, "API.TEST:443", headers)
            with self.assertRaisesRegex(Trap, "invalid-resource"):
                http.fields_entries(headers)
            view = http.message_headers(request)
            self.assertEqual(http.fields_get(view, "x-id"), [b"one", b"two"])
            self.assertEqual(http.fields_edit("delete", view, "x-id"), err("immutable"))
            with self.assertRaisesRegex(Trap, "resource-has-children"):
                http.outgoing_handle(request, None)
            vm.resources.drop(view)
            self.assertEqual(http.message_set("method", request, Case("other", "bad method")), err())
            self.assertEqual(http.message_set("method", request, Case("post")), ok())
            self.assertEqual(http.message_set("path", request, "//api?q=%42"), ok())
            self.assertEqual(http.message_set("path", request, "/bad%"), err())
            self.assertEqual(http.message_set("scheme", request, Case("https")), ok())
            body = http.outgoing_body(request).value
            self.assertEqual(http.outgoing_body(request), err())
            sink = http.outgoing_stream(body).value
            self.assertEqual(http.outgoing_stream(body), err())
            options = http.options()
            for name in ("connect_timeout", "first_byte_timeout", "between_bytes_timeout"):
                self.assertEqual(http.option_get(name, options), None)
                self.assertEqual(http.option_set(name, options, 2_000_000_000), ok())
                self.assertEqual(http.option_get(name, options), 2_000_000_000)
            future = http.outgoing_handle(request, options).value
            pollable = http.response_subscribe(future)
            self.assertFalse(vm.io.ready(pollable))
            self.assertIsNone(http.response_get(future))
            self.assertFalse(broker.calls)
            self.assertEqual(vm.io.write_and_flush(sink, b"hello"), ok())
            with self.assertRaisesRegex(Trap, "resource-has-children"):
                http.finish_outgoing_body(body, None)
            vm.resources.drop(sink)
            trailers = http.fields([("x-end", b"sent")])
            self.assertEqual(http.finish_outgoing_body(body, trailers), ok())
            [(destination, sent, options)] = broker.calls
            self.assertEqual((destination.host, destination.port, destination.scheme), ("api.test", 443, "https"))
            self.assertFalse(destination.permits_resolution())
            self.assertFalse(destination.permits_address("127.0.0.1"))
            self.assertEqual((sent.method, sent.path, sent.body), (Case("post"), "//api?q=%42", b"hello"))
            self.assertEqual(sent.trailers, (("x-end", b"sent"),))
            self.assertEqual(options.connect_timeout, 2_000_000_000)
            broker.response.set_result(Response(201, (("x-id", b"response"),), b"done", (("x-end", b"done"),)))
            vm.io.block(pollable)
            self.assertTrue(vm.io.ready(pollable))
            incoming = http.response_get(future).value.value
            self.assertEqual(http.response_get(future), err())
            vm.resources.drop(pollable)
            vm.resources.drop(future)
            self.assertFalse(broker.stopped.is_set())
            self.assertEqual(http.message_get("status", incoming), 201)
            incoming_body = http.incoming_body(incoming).value
            self.assertEqual(http.incoming_body(incoming), err())
            vm.resources.drop(incoming)
            source = http.incoming_stream(incoming_body).value
            self.assertEqual(http.incoming_stream(incoming_body), err())
            self.assertEqual(vm.io.read(source, 4), ok(b"done"))
            vm.resources.drop(source)
            future_trailers = http.finish_incoming_body(incoming_body)
            self.assertTrue(vm.io.ready(http.trailers_subscribe(future_trailers)))
            self.assertEqual(http.fields_get(http.trailers_get(future_trailers).value.value, "x-end"), [b"done"])
            self.assertEqual(http.trailers_get(future_trailers), err())
        self.assertEqual(len(vm.resources), 0)

    def test_ingress_deny_and_response_outparam(self):
        request = Request(Case("post"), "/test", Case("http"), "localhost", (("x-name", b"demo"),), b"data")

        def guest(handle, outparam):
            http = vm.http
            self.assertEqual(http.message_get("method", handle), Case("post"))
            self.assertEqual(http.message_get("path", handle), "/test")
            body = http.incoming_body(handle).value
            vm.resources.drop(handle)
            source = http.incoming_stream(body).value
            self.assertEqual(vm.io.read(source, 5), ok(b"data"))
            vm.resources.drop(source)
            vm.resources.drop(http.finish_incoming_body(body))
            response = http.response(http.fields(), 200)
            self.assertEqual(http.message_set("status", response, 99), err())
            self.assertEqual(http.message_set("status", response, 202), ok())
            body = http.outgoing_body(response).value
            http.response_set(outparam, ok(response))
            stream = http.outgoing_stream(body).value
            self.assertEqual(vm.io.write_and_flush(stream, b"reply"), ok())
            vm.resources.drop(stream)
            self.assertEqual(http.finish_outgoing_body(body, None), ok())

        with host(grant=grant(AUTHORITY)) as vm:
            for listener, port in (("127.0.0.1", 8081), ("127.0.0.1", 0), ("not/a/host", 8080)):
                self.assertEqual(vm.http.incoming_handle(listener, port, request, guest),
                                 err(Case("HTTP-request-denied")))
            self.assertEqual(vm.http.incoming_handle("127.0.0.1", 8080, request, guest),
                             ok(Response(202, body=b"reply")))
            self.assertEqual(len(vm.resources), 0)
            self.assertEqual(vm.http.incoming_handle("127.0.0.1", 8080, request, lambda *_: None),
                             err(Case("HTTP-response-incomplete")))
        self.assertEqual(len(vm.resources), 0)

    def test_egress_denied_and_invalid_targets_are_not_dispatched(self):
        broker = Broker()
        with host(grant=grant(AUTHORITY, [DENY]), transport=broker.start) as vm:
            for authority in ("else.test", "api.test", "api.test:80"):
                result = vm.http.outgoing_handle(self.request(vm, authority), vm.http.options())
                self.assertEqual(result, err(Case("HTTP-request-denied")))
            self.assertEqual(len(vm.resources), 0)
            request = vm.http.request(vm.http.fields())
            for authority in ("api.test@other", "api.test/path", "[not-ip]", "[::1]:0"):
                self.assertEqual(vm.http.message_set("authority", request, authority), err())
            self.assertEqual(vm.http.outgoing_handle(request, None), err(Case("HTTP-request-URI-invalid")))
            self.assertEqual(broker.calls, [])

    def test_http_body_limits_and_invalid_content_length(self):
        broker = Broker()
        with host(grant=grant(AUTHORITY), transport=broker.start, http_body_limit=3) as vm:
            http = vm.http
            headers = http.fields([("Content-Length", b"2")])
            request = self.request(vm, headers=headers)
            body = http.outgoing_body(request).value
            future = http.outgoing_handle(request, None).value
            self.assertEqual(http.finish_outgoing_body(body, None), err(Case("HTTP-request-body-size", 0)))
            self.assertEqual(http.response_get(future), ok(err(Case("HTTP-request-body-size", 0))))

            request = self.request(vm)
            body = http.outgoing_body(request).value
            stream = http.outgoing_stream(body).value
            failure = vm.io.write_and_flush(stream, b"long")
            self.assertEqual(http.error_code(failure.value.value), Case("HTTP-request-body-size", 3))
            vm.resources.drop(stream)
            self.assertEqual(http.finish_outgoing_body(body, None), err(Case("HTTP-request-body-size", 3)))
            self.assertEqual(broker.calls, [])

    def test_cloned_incoming_fields_are_validated_on_request_dispatch(self):
        for fields in (
            (("Host", b"api.test"),),
            (("invalid name", b"value"),),
            (("x-invalid", b"\0"),),
            (("x-many", b"value"),) * 257,
            (("x-large", b"a" * 65536),),
        ):
            with self.subTest(field=fields[0][0]):
                broker = Broker()
                with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
                    http = vm.http

                    def guest(incoming, outparam):
                        view = http.message_headers(incoming)
                        headers = http.fields_clone(view)
                        vm.resources.drop(view)
                        vm.resources.drop(incoming)
                        outgoing = self.request(vm, headers=headers)
                        future = http.outgoing_handle(outgoing, None).value
                        self.assertEqual(http.response_get(future), ok(err(Case("HTTP-protocol-error"))))
                        vm.resources.drop(future)
                        http.response_set(outparam, ok(http.response(http.fields(), 204)))

                    self.assertEqual(http.incoming_handle("127.0.0.1", 8080, Request(headers=fields), guest),
                                     ok(Response(204)))
                    self.assertEqual(broker.calls, [])
                    self.assertEqual(len(vm.resources), 0)

    def test_cloned_incoming_fields_are_validated_on_response_return(self):
        for section in ("headers", "trailers"):
            with self.subTest(section=section), host(grant=grant(AUTHORITY)) as vm:
                http = vm.http
                invalid = err(Case("HTTP-protocol-error"))

                def guest(incoming, outparam):
                    if section == "headers":
                        fields = http.message_headers(incoming)
                        response = http.response(http.fields_clone(fields), 200)
                    else:
                        body = http.incoming_body(incoming).value
                        trailers = http.finish_incoming_body(body)
                        fields = http.trailers_get(trailers).value.value
                        vm.resources.drop(trailers)
                        response = http.response(http.fields(), 200)
                        body = http.outgoing_body(response).value
                        self.assertEqual(http.finish_outgoing_body(body, http.fields_clone(fields)), invalid)
                    vm.resources.drop(fields)
                    vm.resources.drop(incoming)
                    http.response_set(outparam, ok(response))

                request = Request(**{section: (("Transfer-Encoding", b"chunked"),)})
                self.assertEqual(http.incoming_handle("127.0.0.1", 8080, request, guest), invalid)
                self.assertEqual(len(vm.resources), 0)

    def test_pending_http_cancel_drop_timeout_and_teardown(self):
        for action in ("cancel", "drop", "timeout", "teardown"):
            with self.subTest(action=action):
                broker = Broker()
                with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
                    options = vm.http.options()
                    if action == "timeout":
                        vm.http.option_set("first_byte_timeout", options, 10_000_000)
                    future = vm.http.outgoing_handle(self.request(vm), options).value
                    if action == "cancel":
                        pollable = vm.http.response_subscribe(future)
                        with ThreadPoolExecutor(1) as worker:
                            pending = worker.submit(vm.io.block, pollable)
                            vm.cancel()
                            with self.assertRaises(Cancelled):
                                pending.result(2)
                        self.assertEqual(vm.http.response_get(future), ok(err(Case("connection-terminated"))))
                    elif action == "drop":
                        vm.resources.drop(future)
                    elif action == "timeout":
                        vm.io.block(vm.http.response_subscribe(future))
                        self.assertEqual(vm.http.response_get(future), ok(err(Case("HTTP-response-timeout"))))
                self.assertTrue(broker.stopped.is_set())
                self.assertTrue(broker.response.cancelled())
                self.assertEqual(len(vm.resources), 0)

    def test_cancellation_keeps_already_completed_trailers(self):
        with host(grant=grant(AUTHORITY)) as vm:
            http = vm.http

            def guest(request, _):
                body = http.incoming_body(request).value
                trailers = http.finish_incoming_body(body)
                vm.cancel()
                fields = http.trailers_get(trailers).value.value
                self.assertEqual(http.fields_entries(fields), [("x-end", b"sent")])

            request = Request(trailers=(("x-end", b"sent"),))
            self.assertEqual(http.incoming_handle("127.0.0.1", 8080, request, guest),
                             err(Case("connection-terminated")))
        self.assertEqual(len(vm.resources), 0)

    def test_response_timeout_cancels_without_guest_polling(self):
        broker = Broker()
        with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
            options = vm.http.options()
            vm.http.option_set("first_byte_timeout", options, 100_000_000)
            future = vm.http.outgoing_handle(self.request(vm), options).value
            self.assertEqual(len(broker.calls), 1)
            self.assertTrue(broker.stopped.wait(2))
            self.assertEqual(vm.http.response_get(future), ok(err(Case("HTTP-response-timeout"))))

    def test_broker_completion_and_deadline_are_arbitrated_before_polling(self):
        for arrival in (9, 10, 11):
            with self.subTest(arrival=arrival):
                broker = Broker()
                with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
                    http = vm.http
                    now = 0
                    # Hold the timer callback to exercise the broker completion path.
                    with (
                        patch("p2_host.http.monotonic_ns", side_effect=lambda: now),
                        patch.object(http.deadlines, "add"),
                    ):
                        options = http.options()
                        http.option_set("first_byte_timeout", options, 10)
                        future = http.outgoing_handle(self.request(vm), options).value
                        now = arrival
                        broker.response.set_result(Response(204))
                        now = 12
                        result = http.response_get(future)
                        if arrival < 10:
                            self.assertEqual(http.message_get("status", result.value.value), 204)
                            self.assertFalse(broker.stopped.is_set())
                        else:
                            self.assertEqual(result, ok(err(Case("HTTP-response-timeout"))))
                            self.assertTrue(broker.stopped.wait(2))

    def test_late_completion_cancels_outside_broker_callback_lock(self):
        broker = LockedBroker()
        with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
            http = vm.http
            now = 0
            with (
                patch("p2_host.http.monotonic_ns", side_effect=lambda: now),
                patch.object(http.deadlines, "add"),
            ):
                options = http.options()
                http.option_set("first_byte_timeout", options, 10)
                future = http.outgoing_handle(self.request(vm), options).value
                now = 10
                completion = Thread(target=broker.finish, args=(Response(204),), daemon=True)
                completion.start()
                completion.join(2)
                self.assertFalse(completion.is_alive(), "late completion deadlocked on the broker lock")
                self.assertTrue(broker.stopped.wait(2))
                self.assertEqual(http.response_get(future), ok(err(Case("HTTP-response-timeout"))))

    def test_component_cancel_in_completion_callback_after_worker_start(self):
        broker = LockedBroker()
        with (
            patch.object(broker, "cancel", wraps=broker.cancel) as cancel,
            host(grant=grant(AUTHORITY), transport=broker.start) as vm,
        ):
            http = vm.http
            now = 0
            release_worker = Event()
            component_cancelled = Event()
            workers = []

            def make_worker(*, target, args=(), daemon):
                def run():
                    release_worker.wait()
                    target(*args)

                worker = Thread(target=run, daemon=daemon)
                workers.append(worker)
                return worker

            def cancel_component(_):
                vm.cancel()
                component_cancelled.set()

            with (
                patch("p2_host.http.monotonic_ns", side_effect=lambda: now),
                patch.object(http.deadlines, "add"),
                patch("p2_host.http.Thread", side_effect=make_worker),
            ):
                options = http.options()
                http.option_set("first_byte_timeout", options, 10)
                future = http.outgoing_handle(self.request(vm), options).value
                # This callback runs after Pending's callback, under the broker lock.
                broker.response.add_done_callback(cancel_component)
                now = 10
                completion = Thread(target=broker.finish, args=(Response(204),), daemon=True)
                try:
                    completion.start()
                    completion.join(2)
                    self.assertFalse(completion.is_alive(), "component cancellation deadlocked on the broker lock")
                    self.assertTrue(component_cancelled.is_set())
                    self.assertEqual(len(workers), 1)
                    self.assertTrue(workers[0].is_alive())
                    cancel.assert_not_called()
                finally:
                    release_worker.set()
            workers[0].join(2)
            self.assertFalse(workers[0].is_alive())
            self.assertTrue(broker.stopped.is_set())
            self.assertEqual(http.response_get(future), ok(err(Case("HTTP-response-timeout"))))
            vm.resources.drop(future)
            cancel.assert_called_once_with()
        cancel.assert_called_once_with()

    def test_cancellation_worker_start_failure_retains_cleanup(self):
        for action in ("cancel", "drop", "teardown"):
            with self.subTest(action=action):
                broker = Broker()
                with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
                    http = vm.http
                    now = 0
                    with (
                        patch("p2_host.http.monotonic_ns", side_effect=lambda: now),
                        patch.object(http.deadlines, "add"),
                    ):
                        options = http.options()
                        http.option_set("first_byte_timeout", options, 10)
                        future = http.outgoing_handle(self.request(vm), options).value
                        pending = vm.resources.get(future).value
                        now = 10
                        with (
                            patch.object(Thread, "start", side_effect=RuntimeError("thread exhaustion")),
                            self.assertLogs("p2_host.http", level="ERROR"),
                        ):
                            broker.response.set_result(Response(204))
                    self.assertEqual(http.response_get(future), ok(err(Case("HTTP-response-timeout"))))
                    self.assertIn(pending.cancel, vm.wakeup._on_cancel)
                    self.assertFalse(broker.stopped.is_set())
                    if action == "cancel":
                        vm.cancel()
                    elif action == "drop":
                        vm.resources.drop(future)
                    if action != "teardown":
                        self.assertTrue(broker.stopped.is_set())
                        self.assertNotIn(pending.cancel, vm.wakeup._on_cancel)
                self.assertTrue(broker.stopped.is_set())
                self.assertEqual(len(vm.resources), 0)

    def test_timeout_during_transport_startup_reclaims_response_future(self):
        broker = FailingCancelBroker()
        with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
            http = vm.http
            now = 0
            expired = []
            with (
                patch("p2_host.http.monotonic_ns", side_effect=lambda: now),
                patch.object(http.deadlines, "add", side_effect=expired.append),
            ):
                options = http.options()
                http.option_set("first_byte_timeout", options, 10)

                def expire_during_start():
                    nonlocal now
                    now = 10
                    expired[0].expire()

                broker.on_start = expire_during_start
                with self.assertRaisesRegex(RuntimeError, "cancellation failed"):
                    http.outgoing_handle(self.request(vm), options)
                self.assertTrue(broker.stopped.is_set())
                self.assertEqual(len(vm.resources), 0)

    def test_dropped_body_aborts_deferred_request(self):
        broker = Broker()
        with host(grant=grant(AUTHORITY), transport=broker.start) as vm:
            request = self.request(vm)
            body = vm.http.outgoing_body(request).value
            future = vm.http.outgoing_handle(request, None).value
            vm.resources.drop(body)
            self.assertEqual(vm.http.response_get(future), ok(err(Case("connection-terminated"))))
            self.assertEqual(broker.calls, [])
