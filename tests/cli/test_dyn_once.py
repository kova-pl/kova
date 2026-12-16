"""M11.7: dynamic dispatch borrows a receiver; the public call consumes its owner."""

import os
import subprocess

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


def test_independent_provider_cleanup(kova):
    provider = kova.source("provider.kova", PROVIDER)
    client = kova.source("client.kova", CLIENT)
    obj = kova.directory / "provider.o"
    exe = kova.directory / ("once.exe" if os.name == "nt" else "once")
    kova.run("build", provider, "--verify-llvm", "--emit-obj", "-o", obj)
    (kova.directory / "provider.bmeta").write_bytes(kova.run("check", provider, "--emit-bmeta").stdout)
    (kova.directory / provider).unlink()
    kova.run("build", client, "--verify-llvm", f"--link-lib={obj}", "-o", exe)
    result = subprocess.run([exe], capture_output=True, text=True, timeout=30)
    assert result.returncode == 42, result
    assert result.stdout.splitlines() == ["run 42", "drop 42", "drop 1"]


@pytest.mark.parametrize("reuse", ["job.invoke()", "b.run()"])
def test_consumed_callback_cannot_be_reused(kova, reuse):
    kova.source("provider.kova", PROVIDER)
    client = kova.source("client.kova", CLIENT.replace(
        "return job.invoke()", f"let first = job.invoke()\n    return {reuse}"))
    errors = kova.diagnostics(client)
    assert [e["code"] for e in errors] == ["E0208"], errors
