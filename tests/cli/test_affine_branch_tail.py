"""Braces must not change ownership transfer at the end of an expression arm."""

import pytest


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("tail", ["token", "{ token }", "move token"])
def test_selected_payload_drops_only_after_its_new_owner_is_done(kova, opt, tail):
    source = kova.source("drop.kova", """
@unique
struct Token { id: i64 }
impl Drop for Token {
    fn drop(move self) -> void { println(f"drop {self.id}") }
}
fn main() -> i64 {
    let source: Result[Token, i64] = Ok(Token { id: 42 })
    let out = match source {
        Ok(move token) => TAIL,
        Err(_) => { return 1 },
    }
    println(f"value {out.id}")
    return out.id
}
""".replace("TAIL", tail))
    result = kova.run("run", source, "--verify-llvm", f"--opt={opt}", status=42)
    assert result.stdout.splitlines() == [b"value 42", b"drop 42"]


@pytest.mark.parametrize("tail", ["old", "{ old }"])
def test_transferred_outer_owner_is_unavailable_after_match(kova, tail):
    source = kova.source("again.kova", """
import std.collections.{Vec}
fn choose(flag: bool) -> i64 {
    let mut old = Vec[i64].new()
    old.push(42)
    let next = match flag {
        true => TAIL,
        false => { return 1 },
    }
    old.drop()
    return next[0]
}
fn main() -> i64 { return choose(true) }
""".replace("TAIL", tail))
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0208" and "old" in e["message"] for e in errors), errors


def test_callback_tuple_contains_live_owned_nodes(kova):
    source = kova.source("callback.kova", """
import std.collections.{Vec}
struct Node { label: String }
struct Spec[T] { project: fn(T) -> (Vec[i64], Result[Vec[Node], String]) }
fn project[T](spec: Spec[T], value: T) -> i64 {
    let cb = spec.project
    let (move deps, move result) = cb(value)
    let next = match result {
        Ok(move nodes) => nodes,
        Err(_) => { return 1 },
    }
    assert_eq(next.len(), 1)
    assert_eq(next[0].label, "Idle")
    return deps[0]
}
fn main() -> i64 {
    let spec = Spec[i64] { project: |x: i64| {
        let mut deps = Vec[i64].new()
        deps.push(x)
        let mut nodes = Vec[Node].new()
        nodes.push(Node { label: "Idle" })
        return (move deps, Ok(move nodes))
    } }
    return project(spec, 42)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem", status=42)
