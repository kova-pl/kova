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
