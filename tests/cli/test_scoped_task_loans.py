"""Structured stack reads through the exact callback argument of std.task.scope."""

import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler


PROGRAM = """import std.task.{TaskMgr, TaskScope, scope}
import std.time.{Deadline}

fn main() -> i64 {
    let pool = TaskMgr.isolated(2, 0)
    defer pool.destroy()
    let numbers: [2]i64 = [19, 23]
    let window = numbers[..]
    let answer = scope[i64](pool, Deadline.none(), |group| {
        assert(group.spawn(move || {
            assert(window[0] + window[1] == 42)
        }).is_ok())
        return 42
    })
    return answer catch { return 1 }
}
"""


def test_renamed_scope_and_read(tmp_path):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    compiler.run("check", compiler.source("read.kova", PROGRAM))


@pytest.mark.parametrize("old,new", [
    ("let numbers:", "let mut numbers:"),
    ("let window =", "let mut window ="),
    ("group.spawn", "pool.spawn"),
    ("assert(group.spawn", "let group2 = group\n        assert(group2.spawn"),
    ("assert(group.spawn", "let other = TaskScope.new(pool, Deadline.none())\n        assert(other.spawn"),
    ("let window = numbers[..]", "let original = numbers[..]\n    let window = original"),
    ("assert(window[0]", "let local = window\n            assert(local[0]"),
    ("assert(group.spawn", "let nested: [2]i64 = [19, 23]\n        let temp = nested[..]\n        assert(group.spawn"),
])
def test_no_loan_without_direct_read_and_drain(tmp_path, old, new):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = PROGRAM.replace(old, new)
    if "let nested" in new:
        text = text.replace("window[", "temp[")
    diagnostics = compiler.diagnostics(compiler.source("borrow.kova", text))
    assert any(d["code"] == "E0712" for d in diagnostics), diagnostics
