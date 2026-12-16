"""Semantic capability evidence through declarations, instantiation and native calls."""

import json

import pytest


def probe(kova, declaration, ty, bound):
    return kova.source("probe.kova", f"""{declaration}
fn require[T: {bound}]() -> i64 {{ return 42 }}
fn main() -> i64 {{ return require[{ty}]() }}
""")


@pytest.mark.parametrize("decl,ty,bound", [
    ("struct Leaf { value: String }", "Leaf", "Clone"),
    ("struct Pair[T] { first: i64, last: T }", "Pair[Option[String]]", "Copy"),
    ("enum Leaf { First(i64), Second(String) }", "Leaf", "Copy"),
    ("@unique\nstruct Leaf { value: i64 }", "Leaf", "Copy"),
    ("@unique\nstruct Leaf { value: i64 }\nimpl Drop for Leaf { fn drop(move self) {} }", "Leaf", "Copy"),
    ("@unique\nstruct Leaf { value: i64 }\nimpl Leaf { fn clone(self) -> i64 { return 42 } }", "Leaf", "Clone"),
    ("struct Leaf { ptr: *mut i64 }", "Leaf", "Sync"),
    ("struct Leaf { ptr: *mut i64 }", "Leaf", "Send"),
    ("trait Read { fn read(self) -> i64 }", "dyn Read", "Send"),
    ("", "[]mut i64", "Sync"),
    ("", "[]mut i64", "Copy"),
    ("", "i64", "Undeclared"),
    ("import std.collections.{Vec}", "Vec[i64]", "Copy"),
    ("import std.collections.{Vec}", "Vec[String]", "Clone"),
    ("import std.collections.entity_store.{EntityId}", "EntityId", "Sync"),
    ("import std.collections.{Handle}", "Handle[i64]", "Send"),
])
def test_bound_requires_proof(kova, decl, ty, bound):
    diagnostics = kova.diagnostics(probe(kova, decl, ty, bound))
    assert any(d["code"] == "E0210" and bound in d["message"] for d in diagnostics), diagnostics


@pytest.mark.parametrize("decl,ty,bound", [
    ("struct Pair[T] { first: i64, last: T }", "Pair[Option[i64]]", "Copy + Clone + Send + Sync"),
    ("enum Leaf { First(i64), Second(bool) }", "Leaf", "Copy"),
    ("@derive(Clone)\nstruct Leaf { value: String }", "Leaf", "Clone"),
    ("@unique\nstruct Leaf { value: i64 }\nimpl Leaf { fn clone(self) -> Leaf { return Leaf { value: self.value } } }", "Leaf", "Clone"),
    ("", "[]i64", "Send + Sync"),
    ("import std.collections.{Vec}", "Vec[i64]", "Clone + Send + Sync"),
    ("import std.collections.{Handle}", "Handle[i64]", "Copy + Clone"),
    ("import std.collections.entity_store.{EntityId}", "EntityId", "Copy"),
])
def test_structural_witnesses(kova, decl, ty, bound):
    kova.run("check", probe(kova, decl, ty, bound))


@pytest.mark.parametrize("bound", ["Copy", "Clone"])
def test_copy_supports_explicit_clone(kova, bound):
    source = kova.source("scalar.kova", f"""
fn duplicate[T: {bound}](x: T) -> T {{ return x.clone() }}
fn main() -> i64 {{ return duplicate[i64](42) }}
""")
    kova.run("run", source, status=42)


def test_nominal_trait_and_capability(kova):
    source = kova.source("read.kova", """
trait Read { fn read(self) -> i64 }
struct Value { field: i64 }
impl Read for Value { fn read(self) -> i64 { return self.field } }
fn read[T: Read + Copy](x: T) -> i64 { return x.read() }
fn main() -> i64 { return read(Value { field: 42 }) }
""")
    kova.run("run", source, status=42)


def test_clone_noncopy(kova):
    source = kova.source("string.kova", """
fn duplicate[T: Clone](x: T) -> T { return x.clone() }
fn main() -> i64 {
    let value = "hello"
    if duplicate(value) == value { return 42 }
    return 1
}
""")
    kova.run("run", source, status=42)


def test_handle_does_not_grant_thread_rights(kova):
    source = kova.source("provider.kova", """
package provider
import std.collections.entity_store.{EntityId}
pub fn use_id(id: EntityId) -> i64 { return 42 }
""")
    facts = json.loads(kova.run("check", source, "--emit-bmeta").stdout)["summary"]["semantic_facts"]
    assert facts[0] == 4
    [row] = facts[3]
    known, flags = row[3][1][:2]
    assert known & flags == flags
    assert flags & (128 | 256 | 1024) == 128 | 256 | 1024
    assert flags & (16 | 512) == 0


def test_unique_clone_uses_method_and_consumes_original(kova):
    source = kova.source("ticket.kova", """
@unique
struct Ticket { id: i64 }
impl Ticket {
    pub fn clone(self) -> Ticket { return Ticket { id: self.id } }
    pub fn consume(move self) -> i64 { return self.id }
}
impl Drop for Ticket { fn drop(move self) {} }
fn duplicate[T: Clone](move x: T) -> T { return x.clone() }
fn main() -> i64 {
    let t = Ticket { id: 42 }
    let copy = duplicate(move t)
    return copy.consume()
}
""")
    kova.run("run", source, status=42)


def test_inferred_type_argument_rejects_clone_only(kova):
    source = kova.source("wrong.kova", """
fn duplicate[T: Copy](x: T) -> T { return x.clone() }
fn main() -> i64 { let x = "42"; let y = duplicate(x); return 1 }
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0210" and "Copy" in d["message"] for d in diagnostics), diagnostics


def test_concrete_clone_and_conditional_impl(kova):
    source = kova.source("generic.kova", """
struct Box[T] { data: T }
impl[T: Clone] Box[T] {
    pub fn clone(self) -> Box[T] { return Box[T] { data: self.data.clone() } }
}
fn duplicate[T: Clone](x: T) -> T { return x.clone() }
fn main() -> i64 {
    let x = duplicate(Box[String] { data: "ok" })
    let n = 42
    if x.data == "ok" { return n.clone() }
    return 1
}
""")
    kova.run("run", source, status=42)


def test_clone_template_preconditions_are_checked(kova):
    source = probe(kova, """
struct Box[T] { data: T }
impl[T: Copy] Box[T] {
    pub fn clone(self) -> Box[T] { return Box[T] { data: self.data } }
}
""", "Box[String]", "Clone")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0210" and "Clone" in d["message"] for d in diagnostics), diagnostics


def test_direct_clone_does_not_replace_declared_method(kova):
    source = kova.source("concrete.kova", """
struct A { number: i64 }
impl A { fn clone(self) -> i64 { return self.number } }
fn main() -> i64 {
    let x = A { number: 42 }
    return x.clone()
}
""")
    kova.run("run", source, status=42)


@pytest.mark.parametrize("parameter,tail,accepted", [
    ("T: Copy", "T", True),
    ("T", "T", False),
    ("T: Copy", "String", False),
])
def test_uninstantiated_enum_payloads(kova, parameter, tail, accepted):
    source = kova.source("payload.kova", f"""
enum Payload[T] {{ Empty, Pair(i64, T), Other {{ first: i64, second: {tail} }} }}
fn require[T: Copy](move x: T) -> T {{ return move x }}
fn relay[{parameter}](move x: Payload[T]) -> Payload[T] {{ return require(move x) }}
fn main() -> i64 {{ return 42 }}
""")
    if accepted:
        kova.run("check", source)
    else:
        diagnostics = kova.diagnostics(source)
        assert any(d["code"] == "E0913" and "Copy" in d["message"] for d in diagnostics), diagnostics
