from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest

from support import grant, host
from p2_host.cli import CliConfig, CliExit
from p2_host.core import Cancelled, Case, Trap, err, ok
from p2_host.io import Input, Output


class CoreTests(unittest.TestCase):
    def test_cli_capabilities_exit_and_stdio(self):
        config = CliConfig(
            environment={"VISIBLE": "yes", "HIDDEN": "no"},
            arguments=("guest", "arg"), cwd="/hidden", stdin=b"abc", allow_exit=True,
            terminals=frozenset(("stdin", "stderr")),
        )
        captures = bytearray()
        config.stdout = Output(captures.extend)
        with host(cli=config, grant=grant({"env": [{"actions": ["read"], "keys": ["VISIBLE"]}]})) as vm:
            self.assertEqual(vm.cli.get_environment(), [("VISIBLE", "yes")])
            self.assertEqual(vm.cli.get_arguments(), ["guest", "arg"])
            self.assertIsNone(vm.cli.initial_cwd())
            source = vm.cli.get_stdin()
            self.assertEqual(vm.cli.get_terminal("stdin").kind, "terminal-input")
            self.assertIsNone(vm.cli.get_terminal("stderr"))
            self.assertEqual(vm.io.read(source, 1, blocking=True, skip=True), ok(1))
            self.assertEqual(vm.io.read(source, 8), ok(b"bc"))
            self.assertEqual(vm.io.read(source, 1), err(Case("closed")))
            self.assertEqual(vm.io.write_and_flush(vm.cli.get_output("stdout"), b"output"), ok())
            self.assertEqual(captures, b"output")
            failed = vm.io.check_write(vm.cli.get_output("stderr"))
            self.assertEqual(failed.tag, "err")
            self.assertEqual(vm.io.error_debug_string(failed.value.value), "cli-stderr-denied")
            with self.assertRaises(CliExit) as exit_status:
                vm.cli.exit(err())
            self.assertFalse(exit_status.exception.success)
        self.assertEqual(len(vm.resources), 0)
        with host() as denied:
            with self.assertRaisesRegex(Trap, "cli-exit-denied"):
                denied.cli.exit(ok())
            self.assertEqual(denied.io.read(denied.cli.get_stdin(), 1).tag, "err")

    def test_clocks_and_resource_ownership(self):
        released = []
        with host() as vm, host() as other:
            now = vm.clocks.monotonic_now()
            self.assertGreater(vm.clocks.monotonic_resolution(), 0)
            for stamp in (vm.clocks.wall_now(), vm.clocks.wall_resolution()):
                self.assertGreaterEqual(stamp["seconds"], 0)
                self.assertIn(stamp["nanoseconds"], range(1_000_000_000))
            immediate = vm.clocks.subscribe_instant(now)
            self.assertTrue(vm.io.ready(immediate))
            later = vm.clocks.subscribe_duration(2_000_000)
            vm.io.block(later)
            self.assertTrue(vm.io.ready(later))
            owner = vm.io.input(Input(lambda _: b""), release=lambda: released.append("input"))
            poll = vm.io.subscribe_input(owner)
            with self.assertRaisesRegex(Trap, "resource-has-children"):
                vm.resources.drop(owner)
            with self.assertRaisesRegex(Trap, "invalid-resource"):
                other.io.ready(poll)
            vm.resources.drop(poll)
            vm.resources.drop(owner)
            with self.assertRaisesRegex(Trap, "invalid-resource"):
                vm.resources.drop(owner)
            vm.io.subscribe_input(vm.io.input(Input(lambda _: b""), release=lambda: released.append("teardown")))
        self.assertEqual(released, ["input", "teardown"])
        self.assertEqual(len(vm.resources), 0)

    def test_cancellation_wakes_blocked_poll_and_io(self):
        for operation in ("poll", "read", "write", "flush"):
            with self.subTest(operation=operation), host() as vm, ThreadPoolExecutor(1) as worker:
                started = Event()

                def ready():
                    started.set()
                    return False

                source = vm.io.input(Input(lambda _: b"", ready))
                sink = vm.io.output(Output(lambda _: self.fail("write after cancellation"), lambda: 0, ready=ready))
                operations = {
                    "poll": lambda: vm.io.block(vm.io.subscribe_input(source)),
                    "read": lambda: vm.io.read(source, 1, blocking=True),
                    "write": lambda: vm.io.write_and_flush(sink, b"a"),
                    "flush": lambda: vm.io.flush(sink, blocking=True),
                }
                pending = worker.submit(operations[operation])
                started_waiting = started.wait(2)
                vm.cancel()
                self.assertTrue(started_waiting)
                if operation == "poll":
                    with self.assertRaises(Cancelled):
                        pending.result(2)
                else:
                    failure = pending.result(2)
                    self.assertEqual(failure.tag, "err")
                    self.assertEqual(vm.io.error_debug_string(failure.value.value), "cancelled")

    def test_splice_and_write_permits(self):
        data = bytearray()
        with host(cli=CliConfig(stdin=b"abc", stdout=Output(data.extend))) as vm:
            source = vm.cli.get_stdin()
            sink = vm.cli.get_output("stdout")
            with self.assertRaisesRegex(Trap, "write-exceeds-permit"):
                vm.io.write(sink, b"x")
            self.assertEqual(vm.io.splice(sink, source, 2), ok(2))
            self.assertGreater(vm.io.check_write(sink).value, 0)
            self.assertEqual(vm.io.write(sink, b"x"), ok())
            self.assertEqual(vm.io.flush(sink), ok())
            self.assertEqual(data, b"abx")
