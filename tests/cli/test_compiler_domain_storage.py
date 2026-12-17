"""Compiler domain storage is identified by its declaration and source."""
import pytest


def test_reserved_storage_package(kova):
    source = kova.source("impostor.kova", """
package compiler.storage
pub struct DomainVec[T] { payload: T }
fn main() {}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0151" and "compiler.storage" in d["message"]
               for d in diagnostics), diagnostics


def test_unrelated_container_is_ordinary(kova):
    source = kova.source("ordinary.kova", """
struct DomainVec[T] { payload: T }
fn sum(rows: DomainVec[[]i64]) -> i64 { return rows.payload.len() }
""")
    kova.run("check", source)


@pytest.mark.parametrize(("module", "container", "arguments", "code"), [
    ("vec", "DomainVec", "Ticket", "E0713"),
    ("map", "DomainMap", "i64, Envelope", "E0713"),
    ("map", "DomainSet", "Ticket", "E0713"),
    ("vec", "DomainVec", "[]i64", "E0712"),
    ("map", "DomainMap", "i64, Window", "E0712"),
])
def test_storage_only_accepts_copyable_rows(kova, module, container, arguments, code):
    source = kova.source("slot.kova", f"""
import stage1.storage.{module}.{{{container}}}
@unique
struct Ticket {{ id: i64 }}
struct Envelope {{ item: Ticket }}
struct Window {{ items: []i64 }}
fn rejected(rows: {container}[{arguments}]) {{}}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == code and "compiler domain storage" in d["message"]
               for d in diagnostics), diagnostics


def test_domain_evacuation_rebuilds_nested_slots(kova):
    source = kova.source("handoff.kova", """
import stage1.storage.vec.{DomainVec}
import stage1.storage.map.{DomainMap, DomainSet}
import std.mem.{ByteSize, ArenaMgr}

struct Snapshot {
    values: DomainMap[i64, DomainVec[i64]],
    present: DomainSet[i64],
}
fn main() {
    let scratch = ArenaMgr.create(ByteSize.b(1048576))
    let snapshot = with (mem: scratch) {
        let mut row = DomainVec[i64].new()
        row.push(21)
        let values = DomainMap[i64, DomainVec[i64]].new()
        let _ = values.insert(7, row)
        let present = DomainSet[i64].new()
        let _ = present.insert(7)
        let frozen = scratch.evacuate(Snapshot { values: values, present: present })
        row[0] = 9
        values.clear()
        present.clear()
        frozen
    }
    scratch.destroy()
    assert(snapshot.present.contains(7))
    let row = snapshot.values[7]
    let mut sum = row[0]
    for item in row { sum += item }
    assert(sum == 42)
    row.destroy()
    snapshot.values.destroy()
    snapshot.present.destroy()
}
""")
    kova.run("run", source)


@pytest.mark.parametrize(("module", "ty"), [
    ("bytes", "DomainBytes"),
    ("vec", "DomainVec[i64]"),
    ("map", "DomainMap[i64, i64]"),
    ("map", "DomainSet[i64]"),
])
def test_local_domain_handles_cannot_escape(kova, module, ty):
    source = kova.source("escape.kova", f"""
import stage1.storage.{module}.{{{ty.split('[')[0]}}}
import std.mem.{{ByteSize, ArenaMgr}}
fn leak() -> {ty} {{
    let scratch = ArenaMgr.create(ByteSize.b(1048576))
    defer scratch.destroy()
    return with (mem: scratch) {{ {ty}.new() }}
}}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0707" for d in diagnostics), diagnostics


def test_domain_bytes_survive_via_copy_or_detached_owner(kova):
    source = kova.source("bytes_handoff.kova", """
import stage1.storage.bytes.{DomainBytes}
import std.mem.{ByteSize, ArenaMgr}

fn exercise_handoff() -> i64 {
    let scratch = ArenaMgr.create(ByteSize.b(1048576))
    let result = with (mem: scratch) {
        let source = DomainBytes.from_str("before") catch { return 1 }
        assert(source.is_arena_backed())
        let copied = scratch.evacuate(source)
        let detached = source.slice_copy(0, source.len()) catch { return 2 }
        source.clear()
        (copied, detached)
    }
    scratch.destroy()
    let (copies, owned) = result
    // Evacuation allocates in the enclosing domain. slice_copy detaches.
    assert(copies.is_arena_backed())
    assert(!owned.is_arena_backed())
    let text = copies.to_str() catch { return 3 }
    assert(text == "before")
    assert(copies.eq(owned))
    copies.destroy()
    owned.destroy()
    return 0
}

fn main() -> i64 {
    let parent = ArenaMgr.create(ByteSize.b(1048576))
    defer parent.destroy()
    return with (mem: parent) { exercise_handoff() }
}
""")
    kova.run("run", source)


def test_byte_range_append_handles_growth_aliases_and_bounds(kova):
    source = kova.source("append_range.kova", """
import stage1.storage.bytes.{DomainBytes}
import std.bytes.{BytesErr}

fn main() -> Result[void, BytesErr] {
    let data = try DomainBytes.owned_with_capacity(4)
    defer data.destroy()
    try data.append_str("abcd")
    try data.set(2, 0)
    let alias = data
    try data.append_range(alias, 1, 4)
    assert(data.len() == 7)
    let copy = DomainBytes.new()
    defer copy.destroy()
    try copy.append_range(data, 4, 7)
    assert(copy.at(0) == Some(98) && copy.at(1) == Some(0) && copy.at(2) == Some(100))
    try copy.append_range(data, 7, 7)
    assert(copy.append_range(data, -1, 1).is_err())
    assert(copy.append_range(data, 2, 1).is_err())
    assert(copy.append_range(data, 1, 8).is_err())
    assert(copy.len() == 3)
    return Ok(void)
}
""")
    kova.run("run", source)
