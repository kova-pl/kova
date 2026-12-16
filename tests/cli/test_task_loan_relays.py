"""Only a sequence of direct, draining children may relay a stack read."""

import os
from pathlib import Path
import subprocess

import pytest

from test_diag_agent_format import Compiler

BASE = """import std.task.{TaskMgr, TaskScope, scope}
import std.io.{Reactor}
import std.time.{Deadline, Duration}

fn delay() {
    let reactor = Reactor.create()
    defer reactor.destroy()
    assert(reactor.sleep(Duration.from_ms(5)).is_ok())
}

fn main() -> i64 {
    let pool = TaskMgr.isolated(2, 0)
    defer pool.destroy()
    let values: [2]i64 = [20, 22]
    let view = values[..]
    let answer = scope[i64](pool, Deadline.none(), |parent| {
        assert(parent.spawn(move || {
            let result = scope[i64](pool, Deadline.none(), |child| {
                assert(child.spawn(move || {
                    delay()
                    println(f"read {view[0] + view[1]}")
                }).is_ok())
                return 42
            })
            assert(result.is_ok())
            println("inner drained")
        }).is_ok())
        return 42
    })
    println("outer drained")
    return answer catch { return 1 }
}
"""


def compiler(path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(), path)


def native(path, source, opt):
    cli = compiler(path)
    binary = path / "read"
    cli.run("build", cli.source("relay.kova", source), f"--opt={opt}", "--verify-llvm", "-o", binary)
    run = subprocess.run([binary], capture_output=True, timeout=15, text=True)
    assert run.returncode == 42, run
    assert run.stdout.splitlines() == ["read 42", "inner drained", "outer drained"]


@pytest.mark.parametrize("opt", [0, 2])
def test_inherited_scope_read(tmp_path, opt):
    native(tmp_path, BASE, opt)


@pytest.mark.parametrize("old,new", [
    ("child.spawn", "pool.spawn"),
    ("parent.spawn", "pool.spawn"),
    ("let view =", "let mut view ="),
    ("assert(child.spawn", "let other = child\n                assert(other.spawn"),
    ("                    delay()", "                    let copy = view\n                    delay()"),
])
def test_reject_detached_or_unproved_descendant(tmp_path, old, new):
    cli = compiler(tmp_path)
    source = BASE.replace(old, new)
    assert any(d["code"] == "E0712" for d in cli.diagnostics(cli.source("bad.kova", source)))
