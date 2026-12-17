"""Indexed owners can lend a read-only buffer without lending ownership."""

import pytest


BASE = """import std.collections.{Vec}
struct Row { parts: Vec[i64] }
fn read(rows: []Row) -> i64 {
    let fields = rows[0].parts.as_slice()
    return fields[0]
}
fn main() {
    let mut parts = Vec[i64].new()
    parts.push(42)
    let mut rows = Vec[Row].new()
    rows.push(Row { parts: move parts })
    assert_eq(read(rows.as_slice()), 42)
}
"""


@pytest.mark.parametrize("opt", (0, 2))
def test_read_and_end_loan(kova, opt):
    source = BASE.replace("assert_eq(read(rows.as_slice()), 42)", """let mut view = rows.as_mut_slice()
    let slice = view[0].parts.as_slice()
    assert_eq(slice[0], 42)
    view[0].parts.push(43)
    assert_eq(read(rows.as_slice()), 42)""")
    kova.run("run", kova.source("good.kova", source), "--verify-llvm", f"--opt={opt}")


@pytest.mark.parametrize("action,code", [
    ("let stolen = rows[0].parts", "E0713"),
    ("let stolen = move rows[0].parts", "E0713"),
    ("rows[0].parts.drop()", "E0713"),
    ("rows[0].parts.push(99)", "E0712"),
    ("let alias = rows\n    alias[0].parts.push(99)", "E0712"),
    ("let other = rows[0].parts.as_mut_slice()", "E0712"),
])
def test_projection_cannot_consume_or_mutate(kova, action, code):
    source = BASE.replace("return fields[0]", action + "\n    return fields[0]")
    errors = kova.diagnostics(kova.source("bad.kova", source))
    assert any(e["code"] == code and e["line"] >= 5 for e in errors), errors


@pytest.mark.parametrize("source", [
    BASE.replace("-> i64", "-> []i64").replace("return fields[0]", "return fields")
        .replace("read(rows.as_slice())", "read(rows.as_slice())[0]"),
    BASE.replace("assert_eq(read(rows.as_slice()), 42)", """let view = rows.as_slice()
    let fields = view[0].parts.as_slice()
    rows.drop()
    assert_eq(fields[0], 42)"""),
    BASE.replace("[]Row", "[]mut Row").replace("rows.as_slice()", "rows.as_mut_slice()")
        .replace("return fields[0]", "rows[0].parts.push(99)\n    return fields[0]"),
    BASE.replace("[]Row", "[]mut Row").replace("rows.as_slice()", "rows.as_mut_slice()")
        .replace("return fields[0]", "rows[0] = Row { parts: Vec[i64].new() }\n    return fields[0]"),
    """import std.collections.{Vec}
fn leak(values: Vec[i64]) -> []i64 { return values.as_slice() }
""",
])
def test_view_stays_with_its_owner(kova, source):
    errors = kova.diagnostics(kova.source("escape.kova", source))
    assert any(e["code"] == "E0712" for e in errors), errors


MUTABLE = BASE.replace("fn read(rows: []Row) -> i64", "fn edit(mut rows: []mut Row)").replace(
    "let fields = rows[0].parts.as_slice()\n    return fields[0]",
    """let mut fields = rows[0].parts.as_mut_slice()
    fields[0] = 53
    rows[0].parts.push(61)""",
).replace("assert_eq(read(rows.as_slice()), 42)", """let mut view = rows.as_mut_slice()
    edit(mut view)
    let result = view[0].parts.as_slice()
    assert_eq(result[0], 53)
    assert_eq(result[1], 61)""")


@pytest.mark.parametrize("opt", (0, 2))
def test_mutable_projection_writes_through_and_releases(kova, opt):
    kova.run("run", kova.source("edit.kova", MUTABLE), "--verify-llvm", f"--opt={opt}")


@pytest.mark.parametrize("conflict", [
    "let second = rows[0].parts.as_mut_slice()",
    "let other = rows[1].parts.as_slice()",
    "rows[0].parts.push(42)",
    "let _ = rows[0].parts.len()",
    "let alias = rows",
])
def test_mutable_projection_excludes_siblings(kova, conflict):
    source = MUTABLE.replace("fields[0] = 53", conflict + "\n    fields[0] = 53")
    errors = kova.diagnostics(kova.source("sibling.kova", source))
    assert any(e["code"] == "E0712" and e["line"] == 5 for e in errors), errors


@pytest.mark.parametrize("view", ["as_slice", "as_mut_slice"])
def test_projected_view_freezes_parent_of_alias(kova, view):
    source = MUTABLE.replace("let mut fields = rows[0].parts.as_mut_slice()\n    fields[0] = 53", f"""let mut alias = rows
    let fields = alias[0].parts.{view}()
    rows[0].parts.push(53)
    let _ = fields[0]""")
    errors = kova.diagnostics(kova.source("ancestor.kova", source))
    assert any(e["code"] == "E0712" and e["line"] == 6 for e in errors), errors


@pytest.mark.parametrize("body", [
    "return row.contents()",
    "let view = row.contents()\n    return view",
])
def test_custom_receiver_cannot_launder_a_parameter_loan(kova, body):
    source = """import std.collections.{Vec}
struct Row { parts: Vec[i64] }
impl Row {
    fn contents(self) -> []i64 { return self.parts.as_slice() }
}
fn leak(row: Row) -> []i64 {
    """ + body + "\n}\n"
    errors = kova.diagnostics(kova.source("method.kova", source))
    assert any(e["code"] == "E0712" and e["line"] >= 7 for e in errors), errors
