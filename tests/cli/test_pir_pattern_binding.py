"""A pattern defines its payload only on the selected branch."""

import pytest


def test_mutable_entity_payload_begins_after_callback(kova):
    source = kova.source("store.kova", """
import std.collections.entity_store.{EntityStore, EntityId}
struct Entry { value: i64 }
@io
fn write(mut store: EntityStore[Entry], id: EntityId, callback: fn() -> i64) -> i64 {
    let n = callback()
    let Some(mut slot) = store.get_mut(id) else { return 1 }
    slot[0].value = n
    return slot[0].value
}
fn main() -> i64 {
    let mut store = EntityStore[Entry].new()
    let id = store.insert(Entry { value: 0 })
    return write(mut store, id, || { return 42 })
}
""")
    kova.run("run", source, "--verify-llvm", status=42)


def test_variant_defines_all_payloads_after_callback(kova):
    source = kova.source("variant.kova", """
enum Views { Two([]u8, []u8), Empty }
fn go(cb: fn()) -> i64 {
    let a: [1]u8 = [21]
    cb()
    let probe = Views.Two(a[..], a[..])
    return match probe {
        Views.Two(left, right) => builtin.to[i64](left[0]) + builtin.to[i64](right[0]),
        Views.Empty => 0,
    }
}
fn main() -> i64 { return go(|| {}) }
""")
    kova.run("run", source, "--verify-llvm", status=42)


@pytest.mark.parametrize("position", ["selector", "payload", "outer"])
def test_pattern_does_not_hide_existing_loans(kova, position):
    text = """fn go(cb: fn()) -> i64 {
    let a: [1]u8 = [42]
    OUTER
    let probe: Option[[]u8] = Some(a[..])
    SELECTOR
    let Some(slot) = probe else { return 1 }
    PAYLOAD
    return builtin.to[i64](slot[0]) EXTRA
}
fn main() -> i64 { return go(|| {}) }
"""
    text = text.replace("OUTER", "let outer = a[..]; cb()" if position == "outer" else "")
    text = text.replace("EXTRA", "+ builtin.to[i64](outer[0])" if position == "outer" else "")
    text = text.replace("SELECTOR", "cb()" if position == "selector" else "")
    text = text.replace("PAYLOAD", "cb()" if position == "payload" else "")
    errors = kova.diagnostics(kova.source("live.kova", text))
    assert {e["code"] for e in errors} == {"E0912"}, errors
