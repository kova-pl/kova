"""Callback records retain their captures when stored through ordinary methods."""

import pytest


SNAPSHOT = """import std.collections.{SlotMap, SlotKey, Vec}

trait SlotSnapshot {
    type Item
    @no_suspend
    fn snapshot_at(self, key: SlotKey) -> Option[Self.Item]
}

impl[T] SlotSnapshot for SlotMap[T] {
    type Item = T
    @no_suspend
    fn snapshot_at(self, key: SlotKey) -> Option[T] {
        if let Some(view) = self.get(key) { return Some(view[0]) }
        return None
    }
}
"""


def test_scalar_capture_outlives_its_slot(kova):
    src = kova.source("read.kova", SNAPSHOT + """
struct Item { apply: fn(i64) -> i64 }

fn read(slots: SlotMap[Item], key: SlotKey) -> Option[Item] {
    return slots.snapshot_at(key)
}
@io
fn main() {
    let mut slots = SlotMap[Item].new()
    let n = 32
    let key = slots.insert(Item { apply: |x: i64| x + n })
    let item = read(slots, key) ?? { assert(false); return }
    let _ = slots.remove(key)
    assert(read(slots, key).is_none())
    assert_eq(item.apply(10), 42)
}
""")
    kova.run("run", src, "--sanitize=mem", "--verify-llvm")


def test_affine_payload_cannot_be_copied(kova):
    src = kova.source("owned.kova", SNAPSHOT + """
struct Item { payload: Vec[i64] }
fn read(slots: SlotMap[Item], key: SlotKey) -> Option[Item] {
    return slots.snapshot_at(key)
}
""")
    errors = kova.diagnostics(src)
    assert any(e["code"] == "E0713" for e in errors), errors


@pytest.mark.parametrize("named", [False, True], ids=["inline", "named"])
def test_storage_cannot_keep_a_captured_view(kova, named):
    value = "Item { apply: |x: i64| x + view[0] }"
    binding = ""
    if named:
        binding = "let item = " + value
        value = "item"
    src = kova.source("view.kova", SNAPSHOT + f"""
struct Item {{ apply: fn(i64) -> i64 }}
@io
fn leak() -> Option[Item] {{
    let data: [1]i64 = [2]
    let view = data[0..1]
    let mut slots = SlotMap[Item].new()
    {binding}
    let key = slots.insert({value})
    return slots.snapshot_at(key)
}}
""")
    errors = kova.diagnostics(src)
    assert any(e["code"] == "E0712" for e in errors), errors


def test_mutable_receiver_cannot_copy_a_callback_borrow(kova):
    src = kova.source("copy.kova", """
struct Item { apply: fn(i64) -> i64 }
struct Store { slot: Option[Item] }
impl Store {
    fn save(mut self, item: Item) { self.slot = Some(item) }
}
fn leak() -> Store {
    let mut store = Store { slot: None }
    let data: [1]i64 = [2]
    let view = data[0..1]
    store.save(Item { apply: |x: i64| x + view[0] })
    return store
}
""")
    errors = kova.diagnostics(src)
    assert any(e["code"] == "E0712" and e["line"] == 11 for e in errors), errors
