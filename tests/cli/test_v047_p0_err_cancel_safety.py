"""Native regressions for scope cancellation, trap unwind, and cold errors."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class ErrCancelSafetyTest(unittest.TestCase):
    def run_kova(self, source, expected):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "main.kova"
            script.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [KOVA, "run", script], cwd=ROOT, capture_output=True, text=True, timeout=270,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), expected)

    def test_scope_cancellation_and_elapsed_deadline_run_errdefer(self):
        self.run_kova(r"""
import std.sync.{Channel}
import std.time.{Deadline}
import std.task.{SpawnErr, TaskMgr, TaskScope, monotonic_now_ns}

extern "C" fn keel_task_is_canceled() -> bool

fn main() {
    let manager = TaskMgr.new(2)
    defer manager.destroy()
    let parent = TaskScope.new(manager, Deadline.none())
    defer parent.destroy()
    let ready = Channel[i64].create(1)
    defer ready.destroy()
    let gate = Channel[i64].create(1)
    defer gate.destroy()
    parent.spawn(move || {
        let inner = TaskScope.new(manager, Deadline.none())
        defer inner.destroy()
        inner.spawn(move || {
            errdefer println("inherited cancellation cleanup")
            ready.send(1) catch { assert(false) }
            assert(gate.recv().is_err())
            let limit = monotonic_now_ns() + 1000000000
            while !unsafe { keel_task_is_canceled() } && monotonic_now_ns() < limit {}
            assert(unsafe { keel_task_is_canceled() })
        }) catch { assert(false) }
        assert(inner.join().is_err())
    }) catch { assert(false) }
    assert_eq(ready.recv() catch { 0 }, 1)
    parent.cancel()
    assert(parent.join() == Err(SpawnErr.Canceled))

    let local = TaskMgr.local(0)
    defer local.destroy()
    let deadline = monotonic_now_ns() + 500000000
    let timed = TaskScope.new(local, Deadline.at_ns(deadline))
    defer timed.destroy()
    timed.spawn(move || {
        errdefer println("elapsed deadline cleanup")
        while monotonic_now_ns() < deadline {}
        assert(!unsafe { keel_task_is_canceled() })
    }) catch { assert(false) }
    assert(local.join(Deadline.none()))
}
""", ["inherited cancellation cleanup", "elapsed deadline cleanup"])

    def test_mutable_receiver_and_parameter_run_trap_cleanups(self):
        self.run_kova(r"""
import std.err.{isolate}

struct State { value: i64 }

impl State {
    fn trap(mut self) {
        defer print_i64(self.value)
        errdefer { self.value += 1 }
        self.value = 41
        assert_msg(false, "borrowed receiver trap")
    }
}

fn trap_parameter(mut value: i64) {
    defer print_i64(value)
    value = 73
    assert_msg(false, "mutable parameter trap")
}

fn main() {
    let receiver = isolate(|| -> void {
        let mut state = State { value: 0 }
        state.trap()
    })
    assert(receiver.is_err())
    let parameter = isolate(|| -> void {
        let mut value = 0
        trap_parameter(mut value)
    })
    assert(parameter.is_err())
}
""", ["42", "73"])

    def test_cold_error_allocation_failure_returns_immortal_sentinel(self):
        self.run_kova(r"""
import std.err.{AnyError}

extern "C" fn keel_cold_err_test_fail_alloc(fail_after: i64)

fn main() {
    let baseline = AnyError.live_count()
    unsafe { keel_cold_err_test_fail_alloc(0) }
    let error = AnyError.coded("LOST", "allocation failed")
    assert_eq(error.depth(), 1)
    assert(error.code() == "OUT_OF_MEMORY" && error.root_code() == "OUT_OF_MEMORY")
    println(error.format_json())
    error.drop()
    assert_eq(AnyError.live_count(), baseline)
}
""", ['{"code":"OUT_OF_MEMORY","message":"cold error allocation failed","site_id":0,"fields":[],"causes":[]}'])


if __name__ == "__main__":
    unittest.main()
