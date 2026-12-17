"""Non-escape proofs on ordinary user functions, including captured forwarding."""

from pathlib import Path

import pytest


def assert_scoped_error(kova, source, code="E0943"):
    errors = kova.diagnostics(source)
    assert any(
        e["code"] == code and "@scoped" in e["message"] and Path(e["file"]).name == source
        for e in errors
    ), errors


APPLY = """
@scoped(action)
fn apply[T](n: T, action: fn(T) -> T) -> T {
    return action(n)
}
"""


@pytest.mark.parametrize("callee", ["apply", "apply[i64]"])
def test_scoped_forwarding(kova, callee):
    source = kova.source("main.kova", APPLY + """
@scoped(action)
fn twice(action: fn(i64) -> i64) -> i64 {
    let n = CALLEE(40, action)
    return CALLEE(n, |x| { return action(x) })
}
fn main() -> i64 {
    return twice(|n| { return n + 1 }) - 42
}
""".replace("CALLEE", callee))
    kova.run("check", source)


@pytest.mark.parametrize("body", [
    "return action",
    "let alias = action; return alias",
    "return |n| { return action(n) }",
    "return |n| { return apply[i64](n, |x| { return action(x) }) }",
    "let holder = Holder { action }; return holder.action",
    "return unchecked(action)",
    "return unchecked(|n| { return action(n) })",
    "let n = apply[i64](40, action); return action",
    "return mixed(action, action)",
])
def test_scoped_escape(kova, body):
    source = kova.source("main.kova", APPLY + """
struct Holder { action: fn(i64) -> i64 }
fn unchecked(cb: fn(i64) -> i64) -> fn(i64) -> i64 { return cb }
@scoped(a)
fn mixed(a: fn(i64) -> i64, b: fn(i64) -> i64) -> fn(i64) -> i64 {
    let _seen = a(0)
    return b
}
@scoped(action)
@io
pub fn escape(action: fn(i64) -> i64) -> fn(i64) -> i64 {
    """ + body + """
}
fn main() -> i64 { return 0 }
""")
    assert_scoped_error(kova, source)


def test_scoped_detached(kova):
    source = kova.source("main.kova", """
import std.task.{TaskMgr}
@scoped(action)
@callback_send(action)
@io
pub fn launch(manager: TaskMgr, action: fn(i64) -> i64) {
    manager.spawn(move || { let _unused = action(0) }) catch { return }
}
fn main() -> i64 { return 0 }
""")
    assert_scoped_error(kova, source)


def test_scoped_extern_without_evidence(kova):
    source = kova.source("main.kova", """
@scoped(action)
extern "C" fn escape(action: fn(i64) -> i64) -> i64
fn main() -> i64 { return 0 }
""")
    assert_scoped_error(kova, source)


@pytest.mark.parametrize("params", ["unknown", "action, action", "n"])
def test_scoped_requires_distinct_callable_parameters(kova, params):
    source = kova.source("main.kova", f"""
@scoped({params})
fn apply(n: i64, action: fn(i64) -> i64) -> i64 {{ return action(n) }}
fn main() -> i64 {{ return 0 }}
""")
    assert_scoped_error(kova, source, "E0905")


def test_scoped_method_argument_after_receiver(kova):
    source = kova.source("main.kova", """
struct Reducer { offset: i64 }
impl Reducer {
    @scoped(operation)
    fn apply(self, operation: fn(i64) -> i64) -> i64 {
        return operation(self.offset)
    }
}
@scoped(action)
fn run(action: fn(i64) -> i64) -> i64 {
    let engine = Reducer { offset: 40 }
    return engine.apply(action)
}
fn main() -> i64 { return run(|x| { return x + 2 }) - 42 }
""")
    kova.run("check", source)


def test_scoped_generic_implementation_checked_on_specialization(kova):
    source = kova.source("main.kova", """
@scoped(action)
pub fn escape[T](action: fn(T) -> T) -> fn(T) -> T { return action }
fn identity(n: i64) -> i64 { return n }
fn main() -> i64 {
    let cb = escape[i64](identity)
    return cb(0)
}
""")
    assert_scoped_error(kova, source)
