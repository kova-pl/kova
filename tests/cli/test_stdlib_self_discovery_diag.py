"""Run with KOVA_BIN set to the Stage-1 compiler."""

from pathlib import Path
import re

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


@pytest.mark.parametrize(("wrong", "correct"), [
    ("std.encoding.json", "std.json"),
    ("std.encoding.toml", "x.toml"),
    ("std.tar", "std.archive.tar"),
])
def test_exact_import_redirect(kova, wrong, correct):
    source = kova.source("redirect.kova", f"import {wrong}\nfn main() -> i64 {{ return 0 }}\n")
    message = f"cannot resolve imported module `{wrong}`"
    hint = f"Use '{correct}'"
    assert_agent(kova, source, "E_IMPORT_HINT", message, hint)
    result = kova.run("check", source, status=1)
    assert any(b"E_IMPORT_HINT" in line and f"{message}. {hint}".encode() in line
               for line in (result.stdout + result.stderr).splitlines())
    kova.run("check", kova.source(source, f"import {correct}\nfn main() -> i64 {{ return 0 }}\n"))


def test_moved_selective_import(kova):
    source = kova.source("moved.kova", "import std.encoding.{JsonCursor as Cursor}\n")
    message = "`JsonCursor` has moved from `std.encoding`"
    hint = "Use 'import std.json.{JsonCursor as Cursor}'"
    assert_agent(kova, source, "E_SYMBOL_MOVED", message, hint)
    result = kova.run("check", source, status=1)
    assert any(b"E_SYMBOL_MOVED" in line and f"{message}. {hint}".encode() in line
               for line in (result.stdout + result.stderr).splitlines())
    kova.run("check", kova.source(source, "import std.json.{JsonCursor as Cursor}\n"))


def test_std_unknown_method_hints_list_at_most_six_public_methods(kova):
    source = kova.source("method.kova", """import std.json.{JsonCursor}
fn wrong(cursor: JsonCursor) { let _ = cursor.expect_eoff() }
""")
    result = kova.run("check", "--format=agent", source, status=1)
    [diagnostic], summary = ndjson(result)
    assert summary["total_errors"] == 1
    assert diagnostic["code"] == "E0201"
    assert diagnostic["msg"] == "unknown method `expect_eoff` on JsonCursor"
    hint = diagnostic["hint"]
    names = re.split(r", |\. Available ", hint.removeprefix("Try "))
    assert names[0] == "expect_eof"
    assert 1 <= len(names) == len(set(names)) <= 6
    cursor = Path(__file__).resolve().parents[2] / "std/json/cursor.kova"
    public = re.findall(r"^\s*pub fn (\w+)\(", cursor.read_text(), re.MULTILINE)
    assert set(names) <= set(public)
    result = kova.run("check", source, status=1)
    assert any(hint.encode() in line and b"E0201" in line
               for line in (result.stdout + result.stderr).splitlines())
