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


@pytest.mark.parametrize("mode", ["isolated(1, 0)", "local(2)"])
def test_scoped_reads_preserve_affinity_check(tmp_path, mode):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = PROGRAM.replace("isolated(2, 0)", mode).replace(
        "fn main()", "@thread_bound\nstruct Affine { n: i64 }\nfn main()"
    ).replace("[2]i64 = [19, 23]", "[2]Affine = [Affine { n: 19 }, Affine { n: 23 }]").replace(
        "window[0] + window[1]", "window[0].n + window[1].n"
    )
    diagnostics = compiler.diagnostics(compiler.source("affine.kova", text))
    assert any(d["code"] == "E0905" and "Sync" in d["message"] for d in diagnostics), diagnostics


def test_untrusted_scope_method_cannot_grant_a_loan(tmp_path):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = PROGRAM.replace(", scope}", "}").replace("fn main()", """struct Fake { n: i64 }
impl Fake {
    fn scope[T](pool: TaskMgr, deadline: Deadline, body: fn(TaskScope) -> T) -> T {
        return body(TaskScope.new(pool, deadline))
    }
}
fn main()""").replace("= scope[i64]", "= Fake.scope[i64]").replace(
        "return answer catch { return 1 }", "return answer"
    )
    diagnostics = compiler.diagnostics(compiler.source("fake.kova", text))
    assert any(d["code"] == "E0712" and "group.spawn" in text.splitlines()[d["line"] - 1]
               for d in diagnostics), diagnostics


def test_nested_slice_needs_separate_owner_proof(tmp_path):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    text = PROGRAM.replace("let window = numbers[..]", """let inner = numbers[..]
    let wrapped: [1][]i64 = [inner]
    let window = wrapped[..]""").replace("window[0] + window[1]", "window[0][0] + window[0][1]")
    diagnostics = compiler.diagnostics(compiler.source("nested.kova", text))
    assert any(d["code"] == "E0712" and "group.spawn" in text.splitlines()[d["line"] - 1]
               for d in diagnostics), diagnostics
