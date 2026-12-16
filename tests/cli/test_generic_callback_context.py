"""Retain an annotated closure's expected argument and effect contract."""

HEADER = """fn apply[R](value: i64, read: @no_suspend fn(i64) -> R) -> R {
    return read(value)
}
fn wait() -> i64 { return select { tick_ns(0) => 0 } }
"""


def test_open_result_infers_parameter_and_keeps_capture(kova):
    source = kova.source("generic.kova", HEADER + """fn main() -> i64 {
    let extra = 2
    let number = apply(40, |v| v + extra)
    let matches = apply(number, |v: i64| v == 42)
    if matches { return number }
    return 0
}
""")
    kova.run("run", source, "--verify-llvm", status=42)


def test_open_result_rejects_hidden_suspend(kova):
    source = kova.source("generic.kova", HEADER + """fn main() -> i64 {
    return apply(40, |v| v + wait())
}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0220" and "wait" in e["message"] for e in errors), errors


def test_generic_closure_result_before_block(kova):
    source = kova.source("generic.kova", """fn apply[T](value: T, f: fn(T) -> T) -> T { return f(value) }
fn identity[R](value: R) -> R { return apply(value, |v: R| -> R { return v }) }
fn main() -> i64 { return identity(42) }
""")
    kova.run("run", source, "--verify-llvm", status=42)


def test_generic_record_literal_inside_typed_closure_is_still_illegal(kova):
    source = kova.source("literal.kova", """fn bad[R](value: R) -> R {
    let f = |v: R| -> R { return R {} }
    return f(value)
}
fn main() {}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0201" and "struct literal" in e["message"] for e in errors), errors
