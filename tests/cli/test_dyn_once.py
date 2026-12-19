"""M11.7: dynamic dispatch borrows a receiver; the public call consumes its owner."""

import os
import subprocess
from pathlib import Path

import pytest


PROVIDER = """package provider
pub trait Job {
    @io
    @no_suspend
    fn run(self) -> i64
}
@unique
struct Action { id: i64 }
impl Drop for Action {
    @io
    @no_suspend
    fn drop(move self) { println(f"drop {self.id}") }
}
impl Job for Action {
    @io
    @no_suspend
    fn run(self) -> i64 { println(f"run {self.id}"); return self.id }
}
@io
pub fn make(id: i64) -> dyn Job { return Action { id: id } }
"""

CALLBACK = """struct Callback { job: dyn Job }
impl Callback {
    @io
    fn invoke(move self) -> i64 { return self.job.run() }
}
"""

CLIENT = """package client
import provider.{Job, make}
""" + CALLBACK + """
fn main() -> i64 {
    let a = make(1)
    let unused = Callback { job: move a }
    let b = make(42)
    let job = Callback { job: move b }
    return job.invoke()
}
"""


def build_consumer(kova, source, consumer, *flags, opt=0):
    provider = kova.source("provider.kova", source)
    client = kova.source("client.kova", consumer)
    obj = kova.directory / "provider.o"
    exe = kova.directory / ("once.exe" if os.name == "nt" else "once")
    kova.run("build", provider, "--verify-llvm", f"--opt={opt}", "--emit-obj", "-o", obj)
    (kova.directory / "provider.bmeta").write_bytes(kova.run("check", provider, "--emit-bmeta").stdout)
    (kova.directory / provider).unlink()
    link = ("build", client, "--verify-llvm", f"--opt={opt}", *flags, f"--link-lib={obj}", "-o", exe)
    kova.run(*link)
    return provider, obj, exe, link


def check_cleanup(kova, source, consumer):
    provider, obj, exe, link = build_consumer(kova, source, consumer)
    result = subprocess.run([exe], capture_output=True, text=True, timeout=30)
    assert result.returncode == 42, result
    assert result.stdout.splitlines() == ["run 42", "drop 42", "drop 1"]
    return provider, obj, exe, link


def test_independent_provider_cleanup(kova):
    check_cleanup(kova, PROVIDER, CLIENT)


@pytest.mark.parametrize("reuse", ["job.invoke()", "b.run()"])
def test_consumed_callback_cannot_be_reused(kova, reuse):
    kova.source("provider.kova", PROVIDER)
    client = kova.source("client.kova", CLIENT.replace(
        "return job.invoke()", f"let first = job.invoke()\n    return {reuse}"))
    errors = kova.diagnostics(client)
    assert [e["code"] for e in errors] == ["E0208"], errors


WORKER = """package client
import provider.{Job, make}
import std.task.{TaskMgr, worker_index}
import std.time.{Deadline}
""" + CALLBACK + """
@unique
struct Request { id: i64, remote: bool }
impl Drop for Request {
    @io
    @no_suspend
    fn drop(move self) {
        assert_eq(worker_index() >= 0, self.remote)
        println(f"drop {self.id}")
    }
}
impl Job for Request {
    @io
    @no_suspend
    fn run(self) -> i64 { println(f"run {self.id}"); return self.id }
}
@io
fn submit[J: Job + Send](manager: TaskMgr, move job: J, execute: bool) -> bool {
    return manager.spawn(move || {
        let erased: dyn Job = move job
        let callback = Callback { job: move erased }
        if execute { let _ = callback.invoke() }
    }).is_ok()
}
fn main() -> i64 {
    let workers = TaskMgr.isolated(1, 2)
    defer workers.destroy()
    assert(submit(workers, Request { id: 1, remote: true }, true))
    assert(submit(workers, Request { id: 2, remote: true }, false))
    assert(workers.join(Deadline.none()))
    workers.close()
    assert(!submit(workers, Request { id: 3, remote: false }, true))
    return 42
}
"""


@pytest.mark.parametrize("mode", ["--sanitize=mem", "--opt=2"])
def test_move_before_erasure(kova, mode):
    kova.source("provider.kova", PROVIDER)
    client = kova.source("worker.kova", WORKER)
    result = kova.run("run", client, "--verify-llvm", mode, status=42)
    assert sorted(result.stdout.splitlines()) == [b"drop 1", b"drop 2", b"drop 3", b"run 1"]


def test_erasure_cannot_invent_send(kova):
    kova.source("provider.kova", PROVIDER)
    client = kova.source("worker.kova", WORKER.replace(
        "    workers.close()", """    let erased = make(4)
    let callback = Callback { job: move erased }
    assert(workers.spawn(move || { let _ = callback.invoke() }).is_ok())
    workers.close()"""))
    errors = kova.diagnostics(client)
    assert any(e["code"] == "E0905" and "Send" in e["message"] for e in errors), errors


def test_consume_receiver_is_part_of_binary_contract(kova):
    # Expose the layout for this separate-compilation test. With an opaque
    # record, clients cannot synthesize field cleanup from a private layout.
    public = PROVIDER + CALLBACK.replace("struct Callback { job:", "pub struct Callback { pub job:").replace(
        "fn invoke(", "pub fn invoke(")
    client = CLIENT.replace(CALLBACK, "").replace(
        "import provider.{Job, make}", "import provider.{Job, Callback, make}")
    provider, obj, exe, link = check_cleanup(kova, public, client)
    exe.unlink()

    # The same slot with a borrowing receiver would leave the object alive
    # after a call. Stale consuming metadata must never link against it.
    kova.source(provider, public.replace("invoke(move self)", "invoke(self)"))
    kova.run("build", provider, "--verify-llvm", "--emit-obj", "-o", obj)
    (kova.directory / provider).unlink()
    rejected = kova.run(*link, status=4)
    assert b"$dynabi$" in rejected.stderr
    assert not exe.exists()


@pytest.mark.parametrize("opt", [0, 2])
def test_cancel_pending_dynamic_callback(kova, opt):
    # Use the same cancellation lineage as the native carrier suite. The
    # dynamic callback lives in the suspended child, past parent destruction
    # on a local carrier. Only its provider's binary contract is available.
    base = Path(__file__).resolve().parents[1] / "v051_carriers" / "cancel.kova"
    client = base.read_text(encoding="utf-8").replace(
        "package carriers.cancel", "package client\nimport provider.{Job, make}").replace(
        "fn parked(reactor", CALLBACK.replace("    @io", "    @io\n    @no_suspend") + "\nfn parked(reactor").replace(
        "    let result = unsafe", """    let erased = make(n)
    let callback = Callback { job: move erased }
    defer { let _ = callback.invoke() }
    let result = unsafe""")
    provider = PROVIDER.replace("@io\npub fn make", "@io\n@no_suspend\npub fn make")
    _, _, exe, _ = build_consumer(kova, provider, client, "--coro-mode=stackless", opt=opt)
    for mode in ("local", "4"):
        env = dict(os.environ, KOVA_TEST_CARRIERS=mode, KOVA_FRAME_TRACE="1")
        result = subprocess.run([exe], capture_output=True, text=True, env=env, timeout=15)
        assert result.returncode == 42, result
        assert result.stdout.splitlines()[1:] == ["cancel requested", "canceled", "run 41", "drop 41", "drained"]
        for event in ("pending", "complete", "destroy"):
            assert f"kova-frame event={event} " in result.stderr, result
