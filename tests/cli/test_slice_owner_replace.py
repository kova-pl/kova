"""A mutable slice permits replacement, not extraction, of an owned place."""

import pytest


SOURCE = """import std.collections.{Vec}

@unique
struct Payload { tag: i64 }
impl Drop for Payload {
    fn drop(move self) { println(f"drop {self.tag}") }
}
struct Cell { value: Payload }
fn index() -> i64 { println("index"); return 0 }
fn next(tag: i64, fail: bool) -> Result[Payload, i64] {
    println(f"read {tag}")
    if fail { return Err(tag) }
    return Ok(Payload { tag: tag + 1 })
}
fn main() -> i64 {
    let mut rows = Vec[Cell].new()
    defer rows.drop()
    rows.push(Cell { value: Payload { tag: 1 } })
    let mut view = rows.as_mut_slice()
    OPERATION
    return 0
}
"""


@pytest.mark.parametrize("operation", [
    "let item = view[0].value",
    "let item = move view[0].value",
    "view[0].value.drop()",
    "view[0].value = move view[0].value",
    "view[0].value = view[0].value",
])
def test_extraction_requires_owner(kova, operation):
    source = kova.source("extract.kova", SOURCE.replace("OPERATION", operation))
    errors = kova.diagnostics(source)
    assert {d["code"] for d in errors} == {"E0713"}, errors


@pytest.mark.parametrize("mode", ["--opt=0", "--opt=2", "--sanitize=mem"])
@pytest.mark.parametrize(("operation", "trace"), [
    ("""view[index()].value = next(view[0].value.tag, false) catch { return 1 }
    println(f"new {view[0].value.tag}")""",
     ["index", "read 1", "drop 1", "new 2", "drop 2"]),
    ("""view[index()].value = next(view[0].value.tag, true) catch {
        println(f"unchanged {view[0].value.tag}")
        return 0
    }
    return 1""",
     ["index", "read 1", "unchanged 1", "drop 1"]),
    ("""let replacement = Cell { value: Payload { tag: 17 } }
    view[index()] = move replacement
    println(f"new {view[0].value.tag}")""",
     ["index", "drop 1", "new 17", "drop 17"]),
])
def test_owned_replacement(kova, operation, trace, mode):
    source = kova.source("replace.kova", SOURCE.replace("OPERATION", operation))
    run = kova.run("run", source, mode, "--verify-llvm")
    assert run.stdout.decode().splitlines() == trace
