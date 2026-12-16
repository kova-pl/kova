"""Pattern projections keep the lifetime of their backing storage."""

import pytest


@pytest.mark.parametrize("body", [
    "let Some(view) = store.get(id) else { return [] }\n    return view",
    "let found = store.get(id)\n    let Some(view) = found else { return [] }\n    return view",
    "if let Some(view) = store.get(id) { return view }\n    return []",
    "return if let Some(view) = store.get(id) { view } else { [] }",
    "return match store.get(id) { Some(view) => view, None => [] }",
    "return match store.get(id) { Some(view) => { view }, None => [] }",
    "match store.get(id) { Some(view) => { return view }, None => { return [] } }",
])
def test_local_store_view_does_not_escape_pattern(kova, body):
    source = kova.source("main.kova", """import std.collections.entity_store.{EntityStore}
fn leak() -> []i64 {
    let mut store = EntityStore[i64].new()
    let id = store.insert(42)
    """ + body + """
}
fn main() -> i64 { return 0 }
""")
    errors = kova.diagnostics(source)
    assert any(e["line"] >= 5 and e["code"] == "E0712" for e in errors), errors


def test_moved_parameter_owns_view_storage(kova):
    source = kova.source("main.kova", """import std.collections.entity_store.{EntityStore, EntityId}
fn leak(move store: EntityStore[i64], id: EntityId) -> []i64 {
    let Some(view) = store.get(id) else { return [] }
    return view
}
fn main() -> i64 { return 0 }
""")
    errors = kova.diagnostics(source)
    assert any(e["line"] == 4 and e["code"] == "E0712" for e in errors), errors


def test_unrelated_local_view_allows_external_return(kova):
    source = kova.source("main.kova", """
import std.collections.entity_store.{EntityStore}
fn pick(input: []i64) -> []i64 {
    let mut store = EntityStore[i64].new()
    let id = store.insert(33)
    let Some(view) = store.get(id) else { return [] }
    assert_eq(view[0], 33)
    let some: Option[[]i64] = Some(input)
    return match some { Some(external) => external, None => [] }
}
fn main() -> i64 {
    let v: []i64 = [42]
    return pick(v)[0]
}
""")
    kova.run("run", source, "--verify-llvm", status=42)
