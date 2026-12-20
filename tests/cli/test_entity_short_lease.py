"""Check both callback contracts and lifetime of directly borrowed views."""

import pytest


HEADER = """import std.collections.entity_store.{EntityStore}
fn wait() -> i64 { return select { tick_ns(0) => 0 } }
fn main() -> i64 {
    let mut store = EntityStore[i64].new()
    let a = store.insert(42)
    let b = store.insert(6)
"""


@pytest.mark.parametrize("body,code", [
    ("return store.read(a, |v| wait() + v) catch { 1 }", "E0220"),
    ("return store.modify(a, |v| wait() + v) catch { 1 }", "E0943"),
    ("return store.modify_pair(a, b, |v, w| wait() + v + w) catch { 1 }", "E0943"),
    ("return store.read(a, |v| { let _ = store.remove(a); return v }) catch { 1 }", "E0713"),
    ("return store.modify(a, |v| { let f = || v; return f() }) catch { 1 }", "E0943"),
    ("return store.modify_pair(a, b, |v, w| { let _ = store.remove(b); return v + w }) catch { 1 }", "E0713"),
])
def test_callback_rejects_suspend_and_reentry(kova, body, code):
    source = kova.source("main.kova", HEADER + "    " + body + "\n}\n")
    errors = kova.diagnostics(source)
    assert any(e["line"] == 7 and e["code"] == code for e in errors), errors


@pytest.mark.parametrize("op", ["store.reserve(4096)", "let _ = store.remove(a)", "store.drop()"])
def test_live_view_rejects_invalidation(kova, op):
    source = kova.source("main.kova", HEADER + """
    let Some(view) = store.get(a) else { return 1 }
    """ + op + """
    return view[0]
}
""")
    errors = kova.diagnostics(source)
    assert any(e["line"] == 9 and e["code"] == "E0712" for e in errors), errors


def test_lease_ends_before_rebind(kova):
    source = kova.source("main.kova", HEADER + """
    let Some(view) = store.get(a) else { return 1 }
    let saved = view[0]
    let number = store.read(a, |v| v) catch { return 2 }
    assert_eq(number, saved)
    let _ = store.remove(a)
    let replacement = store.insert(40)
    assert(store.read(a, |v| { assert(false); return v }).is_err())
    let sum = store.modify_pair(replacement, b, |x, y| {
        x += 2
        y -= 2
        return x
    }) catch { return 3 }
    return sum
}
""")
    kova.run("run", source, "--verify-llvm", status=42)
