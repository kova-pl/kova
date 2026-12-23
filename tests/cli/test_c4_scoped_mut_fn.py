"""Run with KOVA_BIN pointing at the Stage-1 compiler."""

import json
import os
from pathlib import Path
import re
import shutil

import pytest

from test_diag_agent_format import Compiler, ndjson
from tests.migrated_l3.compiler_sidecar import stage_distribution_compiler


CONFORMANCE = Path(__file__).resolve().parents[1] / "conformance"


@pytest.fixture
def kova(tmp_path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)


@pytest.fixture
def bundled_kova(kova, monkeypatch):
    # The bundled effect and qualified-import annotations are only available
    # to standard library sources.
    root = CONFORMANCE.parents[1]
    distribution = kova.directory / "distribution"
    binary = stage_distribution_compiler(kova.executable, distribution)
    for tree in ("std", "core", "runtime"):
        shutil.copytree(root / tree, distribution / tree)
    monkeypatch.setenv("KEEL_INSTALLED_ROOT", str(distribution))
    monkeypatch.setenv("KEEL_SOURCE_ROOT", str(distribution))
    monkeypatch.setenv("KEEL_STD_DIR", str(distribution / "std"))
    monkeypatch.setenv("KOVA_STD_DIR", str(distribution / "std"))
    sources = distribution / "std" / "test-fixtures"
    sources.mkdir()
    return Compiler(binary, sources)


def test_metadata_round_trip(bundled_kova):
    kova = bundled_kova
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/c4_api.kova", """@qualified_imports
package c4_api
pub struct Item {
    pub count: i64,
    pub padding: [1024]i64,
}
@effects_of(callback)
pub fn visit(callback: fn(mut Item, i64) -> i64) -> i64 {
    let mut item = Item { count: 2, padding: [0; 1024] }
    let result = callback(mut item, 3)
    assert_eq(item.count, 5)
    return result
}
""")
    raw = kova.run("check", library, "--emit-bmeta").stdout
    document = json.loads(raw)
    summary = document["summary"]
    [signature] = summary["fns"]
    assert signature["params"] == ["@no_suspend fn(mut c4_api.Item,i64)->i64"]
    assert signature["scoped_mut_cb_mask"] == [1]
    assert "scoped_mut_callbacks_v2" in summary["required_features"]

    metadata = kova.directory / "c4_api.bmeta"
    metadata.write_bytes(raw)
    kova.run("build", library, "--emit-obj", "-o", "c4_api.o")
    (kova.directory / library).unlink()
    consumer = kova.source("consumer.kova", """@qualified_imports
package c4_consumer
import c4_api
fn main() -> i64 {
    assert_eq(c4_api.visit(|item, delta| {
        item.count += delta
        return item.count
    }), 5)
    return 0
}
""")
    kova.run("check", consumer)
    kova.run("run", consumer, "--link-lib=c4_api.o")

    negative_dir = kova.directory / "negative"
    negative_dir.mkdir()
    (negative_dir / "c4_api.bmeta").write_bytes(raw)
    negative = kova.source("negative/main.kova", """@qualified_imports
package c4_consumer
import c4_api
fn may_suspend() -> i64 { return select { tick_ns(0) => 0 } }
fn main() -> i64 { return c4_api.visit(|item, delta| may_suspend()) }
""")
    diagnostics = kova.diagnostics(negative)
    assert any(d["code"] == "E0943" for d in diagnostics), diagnostics
    signature["scoped_mut_cb_mask"] = [0]
    metadata.write_text(json.dumps(document), encoding="utf-8")
    diagnostics = kova.diagnostics(consumer)
    assert any(d["code"] == "E0891" for d in diagnostics), diagnostics


@pytest.mark.parametrize(("source", "code"), [
    ("struct Holder { callback: fn(mut i64) -> i64 }", "E0943"),
    ("enum Holder { Callback(fn(mut i64) -> i64) }", "E0943"),
    ("fn leak(callback: fn(mut i64) -> i64) -> fn(mut i64) -> i64 { return callback }", "E0943"),
    ("struct Box[T] { item: T }\nfn take(box: Box[fn(mut i64) -> i64]) {}", "E0943"),
    ("""trait Api { fn answer(self) -> i64 }
fn erase(callback: fn(mut i64) -> i64) {
    let erased: dyn Api = callback
}""", "E0943"),
    ("""import std.task.{TaskMgr}
fn escape(manager: TaskMgr, callback: fn(mut i64) -> i64) {
    let _ = manager.spawn(|| {
        let mut n: i64 = 0
        let _ = callback(mut n)
    })
}""", "E0943"),
    ("""fn invoke(callback: fn(mut i64) -> i64) -> i64 {
    let mut value: i64 = 0
    return callback(mut value)
}
fn wait() -> i64 { return select { tick_ns(0) => 0 } }
fn main() -> i64 { return invoke(|value| wait()) }""", "E0943"),
    ("""fn leak(callback: fn(mut [4]i64) -> []i64) {}
fn main() -> i64 {
    leak(|item| { return item[..] })
    return 0
}""", "E0707"),
    ("""struct Inner { count: i64 }
struct Item { child: ref Inner }
fn leak(callback: fn(mut Item) -> ref Inner) {}
fn main() -> i64 {
    leak(|item| { return item.child })
    return 0
}""", "E0707"),
    ("""struct ItemView { view: []i64 }
fn leak(callback: fn(mut [4]i64) -> ItemView) {}
fn main() -> i64 {
    leak(|item| { return ItemView { view: item[..] } })
    return 0
}""", "E0707"),
])
def test_scoped_callback_rejection(kova, source, code):
    name = kova.source("invalid.kova", source + "\n")
    assert code in {d["code"] for d in kova.diagnostics(name)}


def test_agent_repair(kova):
    source = kova.source("escape.kova", "pub struct Holder { callback: fn(mut i64) -> i64 }\n")
    [record], summary = ndjson(kova.run("check", "--format=agent", source, status=1))
    assert record["code"] == "E0943"
    path, line, col = record["loc"].rsplit(":", 2)
    assert (kova.directory / path).resolve() == (kova.directory / source).resolve()
    assert (line, col) == ("1", "31")
    assert "Pass it directly" in record["hint"]
    assert summary["total_errors"] == 1


def test_offline_explain_scoped_callback(kova):
    result = kova.run("explain", "--diagnostic", "E0943")
    assert not result.stderr
    card = json.loads(result.stdout)
    assert card["schema"] == "kova.diag-explain.v1"
    assert card["code"] == "E0943"
    assert all(word in card["invariant"] for word in ("suspend", "overlap", "escape", "masks"))
    assert "fn(*mut T)" in card["wrong"]
    assert "visit(|item| { item.count += 1 })" in card["right"]


@pytest.mark.parametrize("second", ["item", "mut item"])
def test_implicit_aggregate_loan_rejects_overlap(kova, second):
    source = kova.source("overlap.kova", """package main
struct Item { label: String }
fn update(mut first: Item, mut second: Item) {
    first.label = "first"
    second.label = "second"
}
fn main() -> i64 {
    let mut item = Item { label: "initial" }
    update(item, """ + second + """)
    return 0
}
""")
    assert any(d["code"] == "E0944" for d in kova.diagnostics(source))


def test_thread_local_aggregate_loans(kova):
    declarations = """struct Item { label: String }
struct Pair { left: Item, right: Item }
@thread_local
let mut pair: Pair = Pair { left: Item { label: "l" }, right: Item { label: "r" } }
fn update(mut first: Item, mut second: Item) {
    first.label = "first"
    second.label = "second"
}
"""
    good = kova.source("distinct.kova", declarations + "fn main() { update(pair.left, pair.right) }")
    kova.run("check", good)
    bad = kova.source("overlap.kova", declarations + "fn main() { update(pair.left, pair.left) }")
    assert any(d["code"] == "E0944" for d in kova.diagnostics(bad))


def test_overlapping_mutable_arguments(kova):
    source = kova.source("overlap.kova", """fn invoke(callback: fn(mut i64, mut i64) -> i64) -> i64 {
    let mut value: i64 = 1
    return callback(mut value, mut value)
}
""")
    diagnostics = kova.diagnostics(source)
    assert any("overlap" in diagnostic["message"].lower() for diagnostic in diagnostics), diagnostics


@pytest.mark.parametrize("arguments", ["mut p.count, mut q.count", "mut p.count, mut q.other"])
def test_aliased_reference_arguments(kova, arguments):
    source = kova.source("reference_overlap.kova", """struct Pair { count: i64, other: i64 }
fn invoke(mut p: ref mut Pair, callback: fn(mut i64, mut i64) -> i64) -> i64 {
    let mut q = p
    return callback(""" + arguments + """)
}
""")
    assert any(d["code"] == "E0943" for d in kova.diagnostics(source))


def test_disjoint_reference_fields(kova):
    source = kova.source("reference_fields.kova", """struct Pair { count: i64, other: i64 }
fn invoke(mut p: ref mut Pair, callback: fn(mut i64, mut i64) -> i64) -> i64 {
    return callback(mut p.count, mut p.other)
}
""")
    kova.run("check", source)


def test_aliased_nested_reference_arguments(kova):
    source = kova.source("nested_reference_overlap.kova", """struct Item { count: i64 }
struct Pair { left: ref mut Item, right: ref mut Item }
fn invoke(mut pair: Pair, callback: fn(mut i64, mut i64) -> i64) -> i64 {
    return callback(mut pair.left.count, mut pair.right.count)
}
""")
    assert any(d["code"] == "E0943" for d in kova.diagnostics(source))


@pytest.mark.parametrize(("holder", "destination", "store"), [
    ("struct Holder { view: []i64 }", "ref mut Holder", "dst.view = array[..]"),
    ("struct Holder { views: [1][]i64 }", "ref mut Holder", "dst.views[0] = array[..]"),
    ("", "*mut []i64", "unsafe { *dst = array[..] }"),
])
def test_scoped_slice_assignment_escape(kova, holder, destination, store):
    source = kova.source("assignment_escape.kova", holder + """
fn visit(callback: fn(mut [4]i64, """ + destination + """)) {}
fn main() {
    visit(|array, dst| { """ + store + """ })
}
""")
    assert any(d["code"] == "E0943" for d in kova.diagnostics(source))


@pytest.mark.parametrize(("assignment", "code"), [
    ("cb = raw_identity", "E0202"),
    ("let forged: fn(mut i64) -> *mut i64 = raw_identity", "E0943"),
])
def test_scoped_callback_contract_cannot_be_forged(kova, assignment, code):
    source = kova.source("forged_callback.kova", """@no_suspend
fn raw_identity(p: *mut i64) -> *mut i64 { return p }
fn replace(mut cb: fn(mut i64) -> *mut i64) {
    """ + assignment + """
}
""")
    assert any(d["code"] == code for d in kova.diagnostics(source))


def test_scoped_callback_contract_cannot_be_erased(kova):
    source = kova.source("erased_callback.kova", """fn replace(cb: fn(mut i64) -> *mut i64) {
    let raw: @no_suspend fn(*mut i64) -> *mut i64 = cb
}
""")
    assert any(d["code"] == "E0943" for d in kova.diagnostics(source))


@pytest.mark.parametrize("suspending", [False, True])
@pytest.mark.parametrize("generic", [False, True])
def test_scoped_callback_dependent_effects(bundled_kova, suspending, generic):
    kova = bundled_kova
    helper = """@effects_of(action)
pub fn apply""" + ("[T](value: T, action: fn(T) -> i64)" if generic else "(action: fn() -> i64)") + """ -> i64 {
    return action(""" + ("value" if generic else "") + """)
}
"""
    action = "wait()" if suspending else "7"
    call = "apply[i64](0, |value| " + action + ")" if generic else "apply(|| " + action + ")"
    source = kova.source("dependent_effects.kova", helper + """
fn wait() -> i64 { return select { tick_ns(0) => 0 } }
fn visit(cb: fn(mut i64) -> i64) -> i64 {
    let mut value: i64 = 0
    return cb(mut value)
}
fn main() -> i64 {
    assert_eq(visit(|value| """ + call + """), 7)
    return 0
}
""")
    if suspending:
        assert any(d["code"] == "E0943" for d in kova.diagnostics(source))
    else:
        kova.run("check", source)
        kova.run("run", source)


def assert_mutable_argument_lowering(kova, source, entity, count):
    ir = kova.run("build", source, "--emit-llvm", "--opt=0", "-o", "scoped").stdout.decode()
    callbacks = re.findall(r"^define [^\n]*\$closure\.[^\n]*\n.*?^}", ir, re.MULTILINE | re.DOTALL)
    scoped = [body for body in callbacks if "$scoped_mut." in body.splitlines()[0]]
    assert len(scoped) == count
    assert any(body.splitlines()[0].count("$scoped_mut.") == 2 for body in scoped)
    for body in scoped:
        params = body.splitlines()[0].split(",")
        for param in (p for p in params if "$scoped_mut." in p):
            assert "ptr noalias" in param and "nonnull" in param, param
            assert "nocapture" in param or "captures(none)" in param, param
        assert not re.search(r"\b(load|store|alloca)\s+(?:\[1024 x i64\]|%struct\." + entity + r"\b)", body), body
        assert "llvm.memcpy" not in body


def test_mutable_argument_lowering(kova):
    source = CONFORMANCE / "c4_scoped_mut_fn_p0.kova"
    kova.run("run", source)
    assert_mutable_argument_lowering(kova, source, "Item", 2)


def test_entity_store_leases(kova):
    fixture = CONFORMANCE / "c4_entity_store_lease.kova"
    kova.run("run", fixture, "--sanitize=mem")
    assert_mutable_argument_lowering(kova, fixture, "LargeEntity", 6)
