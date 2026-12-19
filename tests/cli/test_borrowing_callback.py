"""fn(T) borrows unique arguments independently of closure capture mode."""

import pytest


SOURCE = """import std.collections.{Vec}
@unique
struct Payload { tag: i64 }
impl Drop for Payload {
    fn drop(move self) { println(f"drop {self.tag}") }
}
struct Cell { value: Payload }
fn read(value: Payload) -> i64 { return value.tag }
fn take(move value: Payload) -> i64 { return value.tag }
fn main() -> i64 {
    let mut rows = Vec[Cell].new()
    defer rows.drop()
    rows.push(Cell { value: Payload { tag: 1 } })
    let view = rows.as_slice()
    let item = Payload { tag: 2 }
    let reader: fn(Payload) -> i64 = read
    OPERATION
    return 0
}
"""


@pytest.mark.parametrize("operation", [
    "let bad: fn(Payload) -> i64 = take",
    "let bad = take",
    "let n = reader(move item)",
    "let n = reader(move view[0].value)",
    "let n = reader(Payload { tag: 4 })",
    "let n = reader(take_owner())",
])
def test_callback_requires_a_live_borrow(kova, operation):
    source = kova.source("invalid.kova", SOURCE.replace("OPERATION", operation)
                         + "fn take_owner() -> Payload { return Payload { tag: 5 } }\n")
    errors = kova.diagnostics(source)
    assert "E0713" in {d["code"] for d in errors}, errors


def test_callback_borrow_survives_indirect_call(kova):
    operation = """assert_eq(reader(view[0].value), 1)
    assert_eq(reader(item), 2)
    let bias = 10
    let callback = |value: Payload| -> i64 { return value.tag + bias }
    assert_eq(callback(view[0].value), 11)
    assert_eq(callback(item), 12)
    assert_eq(take(move item), 2)
    println(f"live {view[0].value.tag}")"""
    source = kova.source("reader.kova", SOURCE.replace("OPERATION", operation))
    run = kova.run("run", source, "--verify-llvm", "--sanitize=mem")
    assert run.stdout.decode().splitlines() == ["drop 2", "live 1", "drop 1"]


@pytest.mark.parametrize("later", ["take(move item)", "take(item)"])
def test_later_argument_cannot_invalidate_reader(kova, later):
    operation = f"""let first = inspect
    let n = first(item, {later})"""
    source = kova.source("late.kova", SOURCE.replace("OPERATION", operation) + """
fn inspect(value: Payload, _n: i64) -> i64 { return value.tag }
""")
    errors = kova.diagnostics(source)
    assert "E0712" in {d["code"] for d in errors}, errors


def test_locked_unique_slot_lends_until_guard_release(kova):
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "conformance/sync_shared_slots.kova"
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")


def test_lend_field_through_raw_place_but_never_transfer_it(kova):
    source = """@unique
struct Payload { tag: i64 }
impl Drop for Payload { fn drop(move self) {} }
struct Row { payload: Payload }
fn inspect(value: Payload) -> i64 { return value.tag }
fn read(p: *mut Row) -> i64 { return inspect(unsafe { (*p).payload }) }
fn main() {}
"""
    kova.run("check", kova.source("place.kova", source))
    invalid = source.replace("inspect(unsafe", "inspect(move unsafe")
    errors = kova.diagnostics(kova.source("transfer.kova", invalid))
    assert "E0713" in {e["code"] for e in errors}, errors
