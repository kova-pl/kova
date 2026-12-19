"""The closure environment can move without taking its caller's argument."""
import pytest

HEADER = """import std.collections.{Vec}
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) { println(f"drop {self.id}") } }
struct Holder { item: Item }
fn inspect[R](items: []Holder, reader: fn(Item) -> R) -> R { return reader(items[0].item) }
fn main() -> i64 {
    let mut items = Vec[Holder].new()
    defer items.drop()
    items.push(Holder { item: Item { id: 1 } })
"""


@pytest.mark.parametrize("body", [
    "let duplicate = inspect(items.as_slice(), |entry: Item| -> Item { return move entry })\n    duplicate.drop()",
    "let _ = inspect(items.as_slice(), |entry: Item| -> i64 { entry.drop(); return 0 })",
    "let _ = inspect(items.as_slice(), |entry: Item| -> i64 { defer entry.drop(); return 0 })",
])
def test_callback_cannot_consume_reader_parameter(kova, body):
    source = kova.source("steal.kova", HEADER + "    " + body + "\n    return 0\n}\n")
    diagnostics = kova.diagnostics(source)
    assert {error["code"] for error in diagnostics} == {"E0713"}, diagnostics
    assert any("borrow" in error["message"] for error in diagnostics), diagnostics


def test_reject_consumption_even_when_callback_not_invoked(kova):
    source = kova.source("escape.kova", HEADER.split("struct Holder")[0] + """
fn install(reader: fn(Item) -> Item) {}
fn main() { install(|entry: Item| -> Item { return move entry }) }
""")
    errors = kova.diagnostics(source)
    assert [e["code"] for e in errors] == ["E0713"]
    assert "borrowed" in errors[0]["message"]


def test_reader_observes_owner_without_releasing_it(kova):
    source = kova.source("read.kova", HEADER + """    for i in 0..2 {
        let tag = inspect(items.as_slice(), |entry: Item| -> i64 { return entry.id })
        assert_eq(tag, 1)
    }
    println("done")
    return 0
}
""")
    result = kova.run("run", source, "--verify-llvm", "--sanitize=mem")
    assert result.stdout.splitlines() == [b"done", b"drop 1"]
