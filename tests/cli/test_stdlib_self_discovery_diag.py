"""Run with KOVA_BIN set to the Stage-1 compiler."""

import pytest

from test_diag_agent_format import ndjson
from test_stdlib_internal_visibility import kova


@pytest.mark.parametrize(("guess", "module"), [
    ("thread", "task"), ("concurrent", "task"),
    ("atomic", "sync"), ("mutex", "sync"), ("channel", "sync"),
    ("vec", "collections"), ("map", "collections"), ("set", "collections"),
    ("error", "err"),
    ("alloc", "mem"), ("arena", "mem"),
    ("string", "text"), ("str", "text"),
])
def test_module_hints(kova, monkeypatch, guess, module):
    if guess == "alloc":
        # The source checkout still ships std.alloc. Test the hint when
        # the selected standard library omits that low-level module.
        std = kova.directory / "std"
        std.mkdir()
        monkeypatch.setenv("KOVA_STD_DIR", str(std))
    source = kova.source("discovery.kova", f"import std.{guess}\nfn main() -> i64 {{ return 0 }}\n")
    assert_agent(kova, source, "E0151", f"cannot resolve imported module `std.{guess}`", f"Try `std.{module}`")


def assert_agent(kova, source, code, message, hint):
    result = kova.run("check", "--format=agent", source, status=1)
    records, summary = ndjson(result)
    assert summary["total_errors"] == summary["shown"] == 1
    assert records == [{
        "code": code,
        "loc": records[0]["loc"],
        "msg": message,
        "hint": hint,
    }]
    assert len(hint.encode("utf-8")) <= 120
    return records[0]


def test_static_method_hints(kova):
    source = kova.source("discovery.kova", """import std.task.{TaskMgr}
fn main() -> i64 { let _ = TaskMgr.create(2); return 0 }
""")
    assert_agent(kova, source, "E0201", "unknown method `create` on TaskMgr",
                 "Try TaskMgr.new, TaskMgr.isolated, TaskMgr.local")


def test_private_literal_hints(kova):
    source = kova.source("discovery.kova", """import std.task.{TaskMgr}
fn main() -> i64 { let _ = TaskMgr { handle: 0 }; return 0 }
""")
    assert_agent(kova, source, "E0212", "cannot construct struct `TaskMgr` with private field `handle` outside package `std.task`",
                 "Try TaskMgr.new, TaskMgr.isolated, TaskMgr.local")


def test_generic_instance_hints(kova):
    source = kova.source("discovery.kova", """pub struct Sample[T] {
    pub ready: T,
}
impl[T] Sample[T] {
    pub fn read(self) -> T { return self.ready }
    pub fn reset(self) -> void {}
    fn readdd(self) -> void {}
}
fn main() -> i64 {
    let sample = Sample[i64] { ready: 3 }
    return sample.readd()
}
""")
    assert_agent(kova, source, "E0201", "unknown method `readd` on Sample[i64]",
                 "Try read, ready. Available read, reset")


def test_error_receiver_does_not_cascade(kova):
    source = kova.source("discovery.kova", "fn main() -> i64 { return missing.again().once_more() }\n")
    records, summary = ndjson(kova.run("check", "--format=agent", source, status=1))
    assert summary["total_errors"] == 1
    assert [(d["code"], d["msg"]) for d in records] == [("E0201", "undefined variable `missing`")]
