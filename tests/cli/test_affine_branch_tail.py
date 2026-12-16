"""Braces must not change ownership transfer at the end of an expression arm."""

import json

import pytest


TOKEN = """@unique
struct Token { id: i64 }
impl Drop for Token {
    fn drop(move self) -> void { println(f"drop {self.id}") }
}
"""


def token_match(arms):
    return TOKEN + """fn main() -> i64 {
    let source: Result[Token, i64] = Ok(Token { id: 42 })
    let out = match source {
        ARMS,
        Err(_) => { return 1 },
    }
    println(f"value {out.id}")
    return out.id
}
""".replace("ARMS", arms)


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("tail", ["token", "{ token }", "move token"])
def test_selected_payload_drops_only_after_its_new_owner_is_done(kova, opt, tail):
    source = kova.source("drop.kova", token_match(f"Ok(move token) => {tail}"))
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


@pytest.mark.parametrize("tail", ["token", "{ token }", "move token"])
def test_borrowed_payload_needs_move_in_the_pattern(kova, tail):
    source = kova.source("borrow.kova", token_match(f"Ok(token) => {tail}"))
    diagnostics = kova.diagnostics(source)
    assert [e["code"] for e in diagnostics] == ["E0713"], diagnostics
    assert "`move token` in the pattern" in diagnostics[0]["message"]
    assert "arm result" in diagnostics[0]["message"]
    compact = kova.run("check", "--format=agent", source, status=1)
    assert "`move token` in the pattern" in json.loads(compact.stdout.splitlines()[0])["msg"]


def test_parameter_borrow_does_not_suggest_pattern_fix(kova):
    source = kova.source("param.kova", TOKEN + """
fn wrong(token: Token) -> Token { return token }
""")
    diagnostics = kova.diagnostics(source)
    assert [e["code"] for e in diagnostics] == ["E0713"], diagnostics
    assert "pattern" not in diagnostics[0]["message"]


@pytest.mark.parametrize("arm, reason", [
    ("Ok(move token) => { let first = move token; token }", "moved value"),
    ('Ok(move token) => { defer println(f"{token.id}"); token }', "active `defer`"),
])
def test_arm_tail_cannot_override_an_existing_consumer(kova, arm, reason):
    diagnostics = kova.diagnostics(kova.source("twice.kova", token_match(arm)))
    assert {e["code"] for e in diagnostics} == {"E0208"}, diagnostics
    assert any(reason in e["message"] for e in diagnostics)


@pytest.mark.parametrize("opt", [0, 2])
def test_guard_fallthrough_selects_one_owner(kova, opt):
    arms = """Ok(move first) if first.id == 0 => first,
        Ok(move second) => second"""
    source = kova.source("guard.kova", token_match(arms))
    result = kova.run("run", source, "--verify-llvm", "--sanitize=mem", f"--opt={opt}", status=42)
    assert result.stdout.splitlines() == [b"value 42", b"drop 42"]
