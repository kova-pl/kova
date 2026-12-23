"""Regression tests for assert_eq failure diagnostics (KOV-1798)."""

from pathlib import Path


def _output(result):
    return (result.stdout + result.stderr).decode("utf-8", errors="replace")


def test_assert_eq_passing_types(kova):
    path = kova.source("assert_eq_pass.kova", """
import std.bytes.{Bytes}
import std.testing.{TestContext}

struct Pair { a: i64, b: i64 }

@test("all_pass")
fn test_all_pass() -> void {
    let ctx = TestContext.new("all_pass_suite")
    let a: i32 = -5
    let b: i32 = -5
    assert_eq(a, b)
    let u1: u32 = 42
    let u2: u32 = 42
    assert_eq(u1, u2)
    assert_eq(3.5, 3.5)
    assert_eq(true, true)
    assert_eq("ok", "ok")
    let bs = Bytes.from_str("hi")
    assert_eq(bs, bs)
    assert_eq(Pair { a: 7, b: 8 }, Pair { a: 7, b: 8 })
    let _ = ctx.is_ok()
}
""")
    result = kova.run("test", path, status=0)
    assert "[PASS] test_all_pass" in _output(result)


def test_assert_eq_i64_failure_includes_span_context_and_values(kova):
    path = kova.source("assert_eq_i64_fail.kova", """@test("math_check")
fn test_i64_fail() -> void {
    assert_eq(1, 2)
}
""")
    result = kova.run("test", path, status=None)
    assert result.returncode != 0
    out = _output(result)
    assert "assert_eq_i64_fail.kova:3:5" in out, out
    assert "(test_i64_fail)" in out, out
    assert "assertion failed" in out, out
    assert "1 != 2" in out, out


def test_assert_eq_run_mode_failure(kova):
    path = kova.source("assert_eq_run_fail.kova", """fn main() -> void {
    assert_eq(1, 2)
}
""")
    result = kova.run("run", path, status=None)
    assert result.returncode != 0
    out = _output(result)
    assert "assert_eq_run_fail.kova:2:5" in out, out
    assert "(main)" in out, out
    assert "1 != 2" in out, out


def test_assert_eq_string_bool_float_failures(kova):
    cases = [
        ("str_fail.kova", 'assert_eq("hello", "world")', '"hello" != "world"'),
        ("bool_fail.kova", "assert_eq(true, false)", "true != false"),
        ("f64_fail.kova", "assert_eq(1.5, 2.5)", "1.5 != 2.5"),
    ]
    for filename, stmt, expected_diff in cases:
        path = kova.source(filename, f'@test("case")\nfn test_case() -> void {{\n    {stmt}\n}}\n')
        result = kova.run("test", path, status=None)
        assert result.returncode != 0
        out = _output(result)
        assert f"{filename}:3:5" in out, out
        assert "(test_case)" in out, out
        assert expected_diff in out, out


def test_assert_eq_bytes_and_struct_no_lowering_ice(kova):
    bytes_path = kova.source("bytes_fail.kova", """import std.bytes.{Bytes}
@test("bytes_case")
fn test_bytes_fail() -> void {
    let a = Bytes.from_str("abc")
    let b = Bytes.from_str("xyz")
    assert_eq(a, b)
}
""")
    res_bytes = kova.run("test", bytes_path, status=None)
    assert res_bytes.returncode != 0
    out_bytes = _output(res_bytes)
    assert "bytes_fail.kova:6:5" in out_bytes, out_bytes
    assert "(test_bytes_fail)" in out_bytes, out_bytes
    assert "left != right" in out_bytes, out_bytes

    struct_path = kova.source("struct_fail.kova", """struct Pair { a: i64, b: i64 }
@test("struct_case")
fn test_struct_fail() -> void {
    assert_eq(Pair { a: 1, b: 2 }, Pair { a: 1, b: 3 })
}
""")
    res_struct = kova.run("test", struct_path, status=None)
    assert res_struct.returncode != 0
    out_struct = _output(res_struct)
    assert "struct_fail.kova:4:5" in out_struct, out_struct
    assert "(test_struct_fail)" in out_struct, out_struct
    assert "left != right" in out_struct, out_struct


def test_assert_eq_uses_active_test_context(kova):
    path = kova.source("ctx_fail.kova", """import std.testing.{TestContext}
fn check_helper(x: i64, y: i64) -> void {
    assert_eq(x, y)
}
@test("ctx_case")
fn test_ctx_fail() -> void {
    let ctx = TestContext.new("custom_suite_ctx")
    check_helper(10, 20)
    let _ = ctx.is_ok()
}
""")
    result = kova.run("test", path, status=None)
    assert result.returncode != 0
    out = _output(result)
    assert "ctx_fail.kova:3:5" in out, out
    assert "(custom_suite_ctx)" in out, out
    assert "10 != 20" in out, out
