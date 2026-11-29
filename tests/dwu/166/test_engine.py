from concurrent.futures import Future, ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import patch

import wasmtime
from wasmtime import component as wasm

from support import ROOT, grant, host
from component_fixture import WitImports
from p2_host.cli import CliConfig
from p2_host.contract import contracts
from p2_host.core import Cancelled, Case, Trap, err, ok
from p2_host.engine import instantiate
from p2_host.filesystem import Preopen, Root
from p2_host.http import HttpFailure, Request, Response, Transfer
from p2_host.imports import bind_imports
from p2_host.io import Output


WIT = "@0.2.0"
CLI_ENV = "wasi:cli/environment" + WIT
CLI_EXIT = "wasi:cli/exit" + WIT
CLI_IN = "wasi:cli/stdin" + WIT
CLI_OUT = "wasi:cli/stdout" + WIT
CLOCK = "wasi:clocks/monotonic-clock" + WIT
WALL = "wasi:clocks/wall-clock" + WIT
POLL = "wasi:io/poll" + WIT
STREAMS = "wasi:io/streams" + WIT
FS = "wasi:filesystem/types" + WIT
PREOPENS = "wasi:filesystem/preopens" + WIT
HTTP = "wasi:http/types" + WIT
EGRESS = "wasi:http/outgoing-handler" + WIT


def component(program, imports):
    fixture = WitImports()
    selections = {}
    for module, operation in imports.values():
        if not operation.startswith("type:"):
            selections.setdefault(module, []).append(operation)
    prefix = fixture.build(selections)
    for alias, (module, name) in imports.items():
        program = program.replace(f"@{alias}@", fixture.ref(module, name.removeprefix("type:")))
    return f"(component {prefix}\n{program})"


class EngineTests(unittest.TestCase):
    def test_pinned_functions_and_resource_ids_link(self):
        modules = {}
        ids = {}
        for corpus in ("wasi-cli-command-0.2.0", "wasi-http-proxy-0.2.0"):
            path = ROOT / "wasm" / "wit-bindgen" / "golden" / corpus / "handles.json"
            metadata = json.loads(path.read_text())
            for fn in metadata["functions"]:
                if fn["direction"] == "import":
                    name = fn["component_id"].split("#", 1)[1]
                    modules.setdefault(fn["module"], set()).add(name)
            ids.update({resource["name"]: resource["type_id"] for resource in metadata["resources"]})
        _, imports, _, _, resource_ids = contracts()
        self.assertEqual(modules, {module: set(functions) for module, functions in imports.items()})
        self.assertEqual(ids, resource_ids)
        self.assertEqual(len(ids), len(set(ids.values())))
        vm = host()
        self.assertEqual(modules, {module: set(functions) for module, functions in bind_imports(vm).items()})
        wat = WitImports().build(dict.fromkeys(modules))
        with instantiate(vm, f"(component {wat})"):
            self.assertEqual(len(vm.resources), 0)
        self.assertEqual(len(vm.resources), 0)

    def test_command_clocks_cli_stdio_filesystem_and_drop(self):
        imports = {
            "arguments": (CLI_ENV, "get-arguments"),
            "environment": (CLI_ENV, "get-environment"),
            "stdin": (CLI_IN, "get-stdin"),
            "stdout": (CLI_OUT, "get-stdout"),
            "input-stream": (STREAMS, "type:input-stream"),
            "output-stream": (STREAMS, "type:output-stream"),
            "read": (STREAMS, "[method]input-stream.read"),
            "check-write": (STREAMS, "[method]output-stream.check-write"),
            "write": (STREAMS, "[method]output-stream.write"),
            "clock": (CLOCK, "now"),
            "wall-clock": (WALL, "now"),
            "timer": (CLOCK, "subscribe-duration"),
            "block": (POLL, "[method]pollable.block"),
            "pollable": (POLL, "type:pollable"),
            "preopens": (PREOPENS, "get-directories"),
            "open": (FS, "[method]descriptor.open-at"),
            "file-read": (FS, "[method]descriptor.read"),
            "descriptor": (FS, "type:descriptor"),
        }
        policy = grant(
            {"env": [{"actions": ["read"], "keys": ["VISIBLE"]}], "fs": [{"actions": ["read"], "paths": ["/cap/**"]}]},
            [{"id": "secret", "domain": "fs", "actions": ["read"], "paths": ["/cap/secret"],
              "reason": {"code": "explicit_denial", "message": "private"}}],
        )
        captured = bytearray()
        vm = host(grant=policy, preopens=[Preopen("/cap", Root({"data": b"ab", "secret": b"hide"}))],
                  cli=CliConfig(environment={"VISIBLE": "yes", "SECRET": "hide"}, arguments=("guest",),
                                stdin=b"x", stdout=Output(captured.extend)))
        program = (Path(__file__).parent / "fixtures" / "command.wat").read_text()
        with instantiate(vm, component(program, imports)) as guest:
            self.assertEqual(guest.run(), 0)
            self.assertEqual(captured, b"ok")
            self.assertEqual(len(vm.resources), 1)
        self.assertEqual(len(vm.resources), 0)

    def test_exit_is_component_local_and_denied_exit_traps(self):
        program = """
        (core func $exit (canon lower (func @exit@)))
        (core module $m
          (import "host" "exit" (func $exit (param i32)))
          (func (export "run") (result i32)
            (call $exit (i32.const 1))
            unreachable))
        (core instance $i (instantiate $m (with "host" (instance (export "exit" (func $exit))))))
        (func $run (result (result)) (canon lift (core func $i "run")))
        (instance (export "wasi:cli/run@0.2.0") (export "run" (func $run)))
        """
        wat = component(program, {"exit": (CLI_EXIT, "exit")})
        with instantiate(host(cli=CliConfig(allow_exit=True)), wat) as guest:
            self.assertEqual(guest.run(), 1)
        with instantiate(host(), wat) as guest:
            with self.assertRaisesRegex(Trap, "cli-exit-denied"):
                guest.run()

    def test_cancellation_interrupts_guest_computation(self):
        entered = Event()
        vm = host(cli=CliConfig(stdout=Output(lambda _: entered.set())))
        program = (Path(__file__).parent / "fixtures" / "spin.wat").read_text()
        wat = component(program, {
            "stdout": (CLI_OUT, "get-stdout"),
            "write": (STREAMS, "[method]output-stream.blocking-write-and-flush"),
        })

        def run():
            with instantiate(vm, wat) as guest:
                return guest.run()

        with ThreadPoolExecutor(1) as worker:
            result = worker.submit(run)
            signalled = entered.wait(2)
            vm.cancel()
            self.assertTrue(signalled)
            with self.assertRaises(Cancelled):
                result.result(2)
        self.assertEqual(len(vm.resources), 0)

    def test_refuses_unknown_and_mismatched_imports(self):
        components = (
            ('''(component (import "wasi:cli/environment@0.2.0"
                  (instance (export "get-arguments" (func (result u32))))))''', "invalid-wit-signature"),
            ('''(component (import "other:package/interface@0.2.0"
                  (instance (export "op" (func)))))''', "unknown-wit-import"),
        )
        for program, failure in components:
            with self.subTest(failure=failure), self.assertRaisesRegex(Trap, failure):
                with instantiate(host(), program):
                    self.fail("invalid component linked")


def proxy():
    imports = {
        "fields": (HTTP, "[constructor]fields"),
        "request": (HTTP, "[constructor]outgoing-request"),
        "authority": (HTTP, "[method]outgoing-request.set-authority"),
        "egress": (EGRESS, "handle"),
        "subscribe": (HTTP, "[method]future-incoming-response.subscribe"),
        "block": (POLL, "[method]pollable.block"),
        "get": (HTTP, "[method]future-incoming-response.get"),
        "status": (HTTP, "[method]incoming-response.status"),
        "response": (HTTP, "[constructor]outgoing-response"),
        "respond": (HTTP, "[static]response-outparam.set"),
        "consume": (HTTP, "[method]incoming-request.consume"),
        "stream": (HTTP, "[method]incoming-body.stream"),
        "read": (STREAMS, "[method]input-stream.blocking-read"),
        "finish": (HTTP, "[static]incoming-body.finish"),
        "trailers": (HTTP, "[method]future-trailers.get"),
        "fields-type": (HTTP, "type:fields"),
        "body": (HTTP, "[method]outgoing-response.body"),
        "output": (HTTP, "[method]outgoing-body.write"),
        "write": (STREAMS, "[method]output-stream.blocking-write-and-flush"),
        "body-finish": (HTTP, "[static]outgoing-body.finish"),
        "pollable": (POLL, "type:pollable"),
        "incoming-request": (HTTP, "type:incoming-request"),
        "incoming-response": (HTTP, "type:incoming-response"),
        "response-outparam": (HTTP, "type:response-outparam"),
        "future-response": (HTTP, "type:future-incoming-response"),
        "future-trailers": (HTTP, "type:future-trailers"),
        "input-stream": (STREAMS, "type:input-stream"),
        "output-stream": (STREAMS, "type:output-stream"),
    }
    program = (Path(__file__).parent / "fixtures" / "proxy.wat").read_text()
    return component(program, imports)


class ProxyTests(unittest.TestCase):
    listen = {"actions": ["listen"], "hosts": ["127.0.0.1"], "ports": [8080]}
    connect = {"actions": ["connect"], "hosts": ["api.test"], "ports": [443]}

    def test_ingress_checks_export_before_allocating_resources(self):
        wrong_signature = """(component
          (core module $m (func (export "handle")))
          (core instance $i (instantiate $m))
          (func $handle (canon lift (core func $i "handle")))
          (instance (export "wasi:http/incoming-handler@0.2.0") (export "handle" (func $handle))))"""
        for wat, trap in (("(component)", "missing-wit-export"), (wrong_signature, "invalid-wit-signature")):
            with self.subTest(trap=trap):
                vm = host(grant=grant({"net": [self.listen]}))
                with instantiate(vm, wat) as guest, patch.object(vm.resources, "add") as add:
                    for _ in range(2):
                        self.assertEqual(guest.handle("127.0.0.1", 8081, Request()), err(Case("HTTP-request-denied")))
                        with self.assertRaisesRegex(Trap, trap):
                            guest.handle("127.0.0.1", 8080, Request(body=b"hello"))
                        self.assertEqual(len(vm.resources), 0)
                    add.assert_not_called()

    def test_ingress_reclaims_resources_after_pre_transfer_failure(self):
        vm = host(grant=grant({"net": [self.listen]}))
        with instantiate(vm, proxy()) as guest:
            request = Request(body=b"echo")
            add = vm.resources.add
            convert = wasm.OwnType.convert_to_c
            outparam_type = wasm.ResourceType.host(guest.ids["response-outparam"])

            def fail_outparam_allocation(kind, value):
                if kind == "response-outparam":
                    raise Trap("resource-limit")
                return add(kind, value)

            def fail_outparam_conversion(ty, store, value, ptr):
                if ty.ty == outparam_type:
                    raise RuntimeError("cannot convert response outparam")
                return convert(ty, store, value, ptr)

            with patch.object(vm.resources, "add", side_effect=fail_outparam_allocation):
                with self.assertRaisesRegex(Trap, "resource-limit"):
                    guest.handle("127.0.0.1", 8080, request)
            self.assertEqual(len(vm.resources), 0)
            with patch.object(wasm.OwnType, "convert_to_c", fail_outparam_conversion):
                with self.assertRaisesRegex(RuntimeError, "cannot convert response outparam"):
                    guest.handle("127.0.0.1", 8080, request)
            self.assertEqual(len(vm.resources), 0)
            self.assertEqual(guest.handle("127.0.0.1", 8080, request), ok(Response(403, body=b"echo")))
            self.assertEqual(len(vm.resources), 0)

    def test_ingress_trap_preserves_transferred_resources_until_teardown(self):
        program = """
        (core module $m (func (export "handle") (param i32 i32) unreachable))
        (core instance $i (instantiate $m))
        (func $handle (param "request" (own @incoming@)) (param "response-out" (own @outparam@))
          (canon lift (core func $i "handle")))
        (instance (export "wasi:http/incoming-handler@0.2.0") (export "handle" (func $handle)))
        """
        wat = component(program, {
            "consume": (HTTP, "[method]incoming-request.consume"),
            "respond": (HTTP, "[static]response-outparam.set"),
            "incoming": (HTTP, "type:incoming-request"),
            "outparam": (HTTP, "type:response-outparam"),
        })
        vm = host(grant=grant({"net": [self.listen]}))
        with instantiate(vm, wat) as guest:
            with self.assertRaisesRegex(wasmtime.WasmtimeError, "unreachable"):
                guest.handle("127.0.0.1", 8080, Request())
            self.assertEqual(len(vm.resources), 2)
        self.assertEqual(len(vm.resources), 0)

    def test_proxy_ingress_egress_and_denial(self):
        def transport(destination, request, options):
            self.assertEqual((destination.host, destination.port), ("api.test", 443))
            self.assertEqual(request, Request(authority="api.test"))
            future = Future()
            future.set_result(Response(201))
            return Transfer(future, lambda: self.fail("completed exchange cancelled"))

        wat = proxy()
        for granted in (True, False):
            policy = grant({"net": [self.listen, self.connect] if granted else [self.listen]})
            vm = host(grant=policy, transport=transport)
            with self.subTest(granted=granted), instantiate(vm, wat) as guest:
                request = Request(body=b"echo")
                self.assertEqual(guest.handle("127.0.0.1", 8081, request), err(Case("HTTP-request-denied")))
                expected = Response(201 if granted else 403, body=b"echo")
                self.assertEqual(guest.handle("127.0.0.1", 8080, request), ok(expected))
                request = Request(body=b"echo", trailers=(("x-end", b"yes"),))
                self.assertEqual(guest.handle("127.0.0.1", 8080, request), ok(expected))
                self.assertEqual(len(vm.resources), 0)
            self.assertEqual(len(vm.resources), 0)

    def test_proxy_receives_typed_broker_failure(self):
        def transport(*_):
            response = Future()
            response.set_exception(HttpFailure(Case("DNS-error", {"rcode": "SERVFAIL", "info-code": 2})))
            return Transfer(response, response.cancel)

        vm = host(grant=grant({"net": [self.listen, self.connect]}), transport=transport)
        with instantiate(vm, proxy()) as guest:
            self.assertEqual(guest.handle("127.0.0.1", 8080, Request(body=b"x")),
                             ok(Response(502, body=b"x")))
            self.assertEqual(len(vm.resources), 0)

    def test_cancels_proxy_wait_and_reclaims_live_resources(self):
        started = Event()
        response = Future()

        def transport(*_):
            started.set()
            return Transfer(response, response.cancel)

        vm = host(grant=grant({"net": [self.listen, self.connect]}), transport=transport)
        wat = proxy()

        def run():
            with instantiate(vm, wat) as guest:
                return guest.handle("127.0.0.1", 8080, Request(body=b"echo"))

        with ThreadPoolExecutor(1) as executor:
            result = executor.submit(run)
            launched = started.wait(2)
            vm.cancel()
            self.assertTrue(launched)
            self.assertEqual(result.result(2), err(Case("connection-terminated")))
        self.assertTrue(response.cancelled())
        self.assertEqual(len(vm.resources), 0)
