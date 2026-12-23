"""Regression tests for KOV-1797 HIR call checks.

Run with KOVA_BIN pointing at the Stage-1 compiler.
"""

import os
from pathlib import Path
import pytest

from test_diag_agent_format import Compiler


@pytest.fixture
def kova(tmp_path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)


def test_unresolved_instance_and_associated_methods_diagnose_e0201(kova):
    source = kova.source("unresolved_methods.kova", """struct Foo { x: i64 }
fn main() {
    let s = "hello"
    let _a = s.nonexistent_method()
    let f = Foo { x: 1 }
    let _b = f.missing()
    let _c = Foo.nope()
}
""")
    diags = kova.diagnostics(source)
    errors = [d for d in diags if d.get("severity") == "error"]
    assert len(errors) == 3, diags
    assert all(d["code"] == "E0201" for d in errors), errors
    messages = "\n".join(d["message"] for d in errors)
    assert "nonexistent_method" in messages
    assert "missing" in messages
    assert "nope" in messages
    assert "$unresolved_call" not in messages


def test_generic_static_assoc_calls_infer_and_resolve_pkg_prefix(kova):
    source = kova.source("generic_assoc_ok.kova", """import std.collections.{Vec}
import std.collections as c
import std.time as t

fn make_vec() -> Vec[i64] {
    return Vec.new()
}

fn main() {
    let mut v1 = Vec[i64].new()
    v1.push(10)
    assert_eq(v1.len(), 1)
    assert_eq(v1.index_get(0), 10)

    let mut v2: Vec[i64] = Vec.new()
    v2.push(42)
    assert_eq(v2.len(), 1)
    assert_eq(v2.index_get(0), 42)

    let mut v3 = make_vec()
    v3.push(7)
    assert_eq(v3.index_get(0), 7)

    let v4 = Vec[t.Duration].new()
    assert_eq(v4.len(), 0)

    let v5 = c.Vec[i64].new()
    assert_eq(v5.len(), 0)
}
""")
    kova.run("run", source)


def test_generic_static_assoc_uninferrable_diagnoses_e0202(kova):
    source = kova.source("generic_assoc_uninferrable.kova", """import std.collections.{Vec}
fn main() {
    let _u = Vec.new()
}
""")
    diags = kova.diagnostics(source)
    errors = [d for d in diags if d.get("severity") == "error"]
    assert any(d["code"] == "E0202" for d in errors), errors
    assert all("$poly" not in d["message"] for d in errors), errors


def test_generic_static_assoc_unresolved_type_arg_diagnoses_e0201(kova):
    source = kova.source("generic_assoc_bad_targ.kova", """import std.collections.{Vec}
import std.time as t
fn main() {
    let _a = Vec[NoSuchType].new()
    let _b = Vec[t.NoSuchType].new()
}
""")
    diags = kova.diagnostics(source)
    errors = [d for d in diags if d.get("severity") == "error"]
    assert len(errors) >= 2, errors
    assert all(d["code"] == "E0201" for d in errors), errors
    assert all("$poly" not in d["message"] for d in errors), errors


def test_assert_eq_operand_type_unification(kova):
    ok_src = kova.source("assert_eq_ok.kova", """fn main() {
    assert_eq(1, 1)
    assert_eq("a", "a")
    let u: u32 = 7
    assert_eq(u, 7)
    assert_eq(7, u)
}
""")
    kova.run("run", ok_src)

    bad_src = kova.source("assert_eq_bad.kova", """fn main() {
    assert_eq("a", 1)
}
""")
    diags = kova.diagnostics(bad_src)
    errors = [d for d in diags if d.get("severity") == "error"]
    assert any(d["code"] == "E0202" for d in errors), errors


def test_fn_mut_param_accepts_mut_arg_and_mutates_caller(kova):
    ok_src = kova.source("fn_mut_ok.kova", """fn inc(mut x: i64) {
    x = x + 1
}

fn apply(f: fn(mut i64) -> void, mut v: i64) -> i64 {
    f(mut v)
    return v
}

fn main() {
    let mut n = 41
    let r = apply(inc, mut n)
    assert_eq(r, 42)
    assert_eq(n, 42)
    let f: fn(mut i64) -> void = inc
    f(mut n)
    assert_eq(n, 43)
}
""")
    kova.run("run", ok_src)

    missing_mut = kova.source("fn_mut_missing.kova", """fn inc(mut x: i64) {
    x = x + 1
}

fn apply(f: fn(mut i64) -> void, mut v: i64) -> i64 {
    f(v)
    return v
}

fn main() {
    let mut n = 41
    let _ = apply(inc, mut n)
}
""")
    diags = kova.diagnostics(missing_mut)
    errors = [d for d in diags if d.get("severity") == "error"]
    assert any(d["code"] == "E0202" for d in errors), errors

    immut_binding = kova.source("fn_mut_immut.kova", """fn inc(mut x: i64) {
    x = x + 1
}

fn main() {
    let n = 41
    let f: fn(mut i64) -> void = inc
    f(mut n)
}
""")
    diags_immut = kova.diagnostics(immut_binding)
    errors_immut = [d for d in diags_immut if d.get("severity") == "error"]
    assert any(d["code"] == "E0203" for d in errors_immut), errors_immut
