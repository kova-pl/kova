"""Lexical loans protect backing storage, not copied String descriptors."""

import pytest


SOURCE = """import std.collections.{Vec}
struct Entry { label: String }
struct Snapshot { text: String, count: i64 }
fn snapshot(items: []Entry) -> Snapshot {
    return Snapshot { text: items[0].label, count: items.len() }
}
fn project(entries: Vec[Entry]) -> Result[Snapshot, String] {
    return Ok(snapshot(entries.as_slice()))
}
fn main() {
    let mut entries = Vec[Entry].new()
    let expected = "a long dynamic string from " + "a different allocation"
    entries.push(Entry { label: expected })
    let label = {
        let view = entries.as_slice()
        view[0].label
    }
    let copy = project(entries) catch { assert(false); return }
    entries.drop()
    assert_eq(label, expected)
    assert_eq(copy.text, expected)
    assert_eq(copy.count, 1)
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_block_field_and_result_from_borrowed_slice(kova, opt):
    kova.run("run", kova.source("value.kova", SOURCE), "--verify-llvm",
             "--sanitize=mem", f"--opt={opt}")


@pytest.mark.parametrize("source,code", [
    ("""import std.collections.{Vec}
struct Entry { label: String }
struct Snapshot { text: String, items: []Entry }
fn leak(entries: Vec[Entry]) -> Result[Snapshot, String] {
    let items = entries.as_slice()
    return Ok(Snapshot { text: items[0].label, items: items })
}
""", "E0712"),
    ("""struct Entry { label: String }
fn leak() -> []u8 {
    let values: [1]Entry = [Entry { label: "inline" }]
    let slice = values[0..1]
    return slice[0].label.as_bytes()
}
""", "E0712"),
    ("""import std.mem.{ArenaMgr, ByteSize}
struct Entry { label: String }
fn leak() -> String {
    let arena = ArenaMgr.new(ByteSize.b(65536))
    defer arena.destroy()
    return with (mem: arena) {
        let items: [1]Entry = [Entry { label: "long dynamic " + "arena-backed text" }]
        let view = items[0..1]
        view[0].label
    }
}
""", "E0707"),
])
def test_views_and_arena_storage_still_cannot_escape(kova, source, code):
    diagnostics = kova.diagnostics(kova.source("escape.kova", source))
    assert any(d["code"] == code for d in diagnostics), diagnostics


def test_later_projection_starts_a_new_loan(kova):
    source = kova.source("repeat.kova", """import std.collections.{Vec}
struct Entry { nodes: Vec[i64] }
fn revisit(mut items: []mut Entry) {
    if items.len() > 0 {
        if items.len() == 1 {
            let mut data = items[0].nodes.as_mut_slice()
            data[0] = 5
        }
    }
    if items.len() == 1 {
        let mut data = items[0].nodes.as_mut_slice()
        assert_eq(data[0], 5)
        data[0] = 6
    }
}
fn main() {
    let mut children = Vec[i64].new()
    children.push(1)
    let mut entries = Vec[Entry].new()
    entries.push(Entry { nodes: move children })
    let mut items = entries.as_mut_slice()
    revisit(mut items)
    let result = items[0].nodes.as_slice()
    assert_eq(result[0], 6)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")
