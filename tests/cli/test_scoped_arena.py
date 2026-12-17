"""Public arena creation and automatic local teardown."""

import os
import re
import subprocess

import pytest


def test_explicit_unbounded_budget(kova):
    source = kova.source("budget.kova", """import std.mem.{ByteSize, ArenaMgr, ArenaRef}
fn main() {
    let bounded = ArenaMgr.new(ByteSize.b(4096))
    defer bounded.destroy()
    let explicit = ArenaMgr.unbounded()
    defer explicit.destroy()
    let Some(checked) = ArenaMgr.try_unbounded() else { assert_msg(false, "creation failed"); return }
    defer checked.destroy()
    assert_eq(bounded.limit_bytes(), 4096)
    assert_eq(explicit.limit_bytes(), 9223372036854775807)
    assert_eq(checked.limit_bytes(), explicit.limit_bytes())
    let by_budget = ArenaMgr.new(ArenaMgr.unbounded_budget())
    defer by_budget.destroy()
    assert_eq(by_budget.limit_bytes(), explicit.limit_bytes())
    let before = explicit.used()
    assert(ArenaRef[i64].try_alloc(checked).is_some())
    assert_eq(explicit.used(), before)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")


def test_scoped_arena_retires_on_success_and_error(kova):
    source = kova.source("scoped.kova", """import std.mem.{ArenaMgr, ByteSize}

struct Summary { len: i64, complete: bool }

fn failed() -> Result[i64, i64] {
    return ArenaMgr.scoped(ByteSize.b(262144), || -> Result[i64, i64] {
        let text = "scratch field:" + "abcdefghijklmnopqrstuvwxyz0123456789"
        if text.len() > 42 { return Err(text.len()) }
        return Ok(0)
    })
}

fn main() -> i64 {
    let outer = ArenaMgr.new(ByteSize.b(131072))
    defer outer.destroy()
    let result = with (mem: outer) {
        let prefix = "lengthy scratch " + "prefix: "
        let report = ArenaMgr.scoped(ByteSize.b(98304), || {
            let text = "lengthy scratch prefix: " + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
            return Summary { len: text.len(), complete: true }
        })
        let tail = prefix + "still live"
        assert_eq(tail.len(), 34)
        report
    }
    assert(result.complete)
    assert_eq(result.len, 76)
    let unexpected = failed() catch n { assert_eq(n, 50); return 0 }
    return 1
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")
    # Runtime emits a high-watermark record on teardown. Use distinct limits
    # to identify the two scratch arenas and the enclosing arena in order.
    executable = kova.directory / ("scope.exe" if os.name == "nt" else "scope")
    kova.run("build", source, "-o", str(executable), "--verify-llvm")
    result = subprocess.run(
        [str(executable)], cwd=kova.directory, capture_output=True, text=True,
        env={**os.environ, "KOVA_ARENA_WARN_BYTES": "1"}, timeout=30, check=True,
    )
    records = re.findall(r"peak used_bytes=(\d+) budget=1 arena_budget=(98304|262144|131072)\b",
                         result.stderr)
    assert [int(limit) for _, limit in records] == [98304, 262144, 131072], result.stderr
    assert all(int(peak) >= 50 for peak, _ in records), records


@pytest.mark.parametrize(("body", "expected"), [
    ("""let value = ArenaMgr.scoped(ByteSize.b(65536), || -> Box[Option[Box[String]]] {
        return Box[Option[Box[String]]] { value: Some(Box[String] { value: "a" + "b" }) }
    })""", "E0707"),
    ("""let f = ArenaMgr.scoped(ByteSize.b(65536), || -> fn() -> i64 {
        let text = "never" + " escape"
        return || -> i64 { return text.len() }
    })""", "E0707"),
    ("""let mut out = "initial"
    let n = ArenaMgr.scoped(ByteSize.b(65536), || -> i64 {
        out = "never" + " escape"
        return 1
    })""", "E0203"),
    ("""let cell = UnsafeCell[String].new("initial")
    let n = ArenaMgr.scoped(ByteSize.b(65536), || -> i64 {
        cell.set("never" + " escape")
        return 1
    })""", "E0209"),
    ("""let cell = UnsafeCell[String].new("initial")
    let publish = || -> i64 { cell.set("never" + " escape"); return 1 }
    let n = ArenaMgr.scoped(ByteSize.b(65536), publish)""", "E0729"),
    ("""let n = ArenaMgr.scoped(ByteSize.b(65536), || -> i64 {
        return select { tick_ns(0) => 42 }
    })""", "E0220"),
])
def test_scoped_arena_rejects_escape_and_suspension(kova, body, expected):
    source = kova.source("escape.kova", """import std.mem.{ArenaMgr, ByteSize, UnsafeCell}
struct Box[T] { value: T }
fn main() {
""" + body + "\n}\n")
    errors = kova.diagnostics(source)
    assert any(error["code"] == expected for error in errors), errors


def test_arena_ref_liveness_in_synchronous_callbacks(kova):
    source = kova.source("live.kova", """import std.mem.{ArenaMgr, ByteSize, ArenaRef}

@io
@no_suspend
fn live(value: ArenaRef[i64]) -> bool {
    return value.is_valid()
}

fn main() {
    let arena = ArenaMgr.new(ByteSize.b(65536))
    defer arena.destroy()
    let Some(value) = ArenaRef[i64].new(arena) else { assert(false); return }
    assert(live(value))
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")
