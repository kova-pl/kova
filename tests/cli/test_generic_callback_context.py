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
