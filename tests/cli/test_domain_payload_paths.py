"""A unary payload must retain the projection paths of its record or tuple."""

import pytest


HEADER = """import std.mem.{ArenaMgr, ByteSize}
struct Pair { first: ArenaMgr, second: ArenaMgr }

fn wrap(a: ArenaMgr, b: ArenaMgr) -> Result[(ArenaMgr, ArenaMgr), i64] {
    return Ok((a, b))
}

fn forward(a: ArenaMgr, b: ArenaMgr) -> Result[(ArenaMgr, ArenaMgr), i64] {
    let p = wrap(a, b)?
    return Ok(p)
}

fn main() -> i64 {
    let a = ArenaMgr.new(ByteSize.b(4096))
    let b = ArenaMgr.new(ByteSize.b(8192))
"""

CASES = [
    "let Ok((x, y)) = wrap(a, b) else { return 3 }",
    "let Ok((x, y)) = forward(a, b) else { return 3 }",
    "let p = Some(Pair { first: a, second: b })\n    let Some(Pair { first: x, second: y }) = p else { return 3 }",
]


def program(binding):
    return HEADER + "    " + binding + """
    x.destroy()
    let n = y.limit_bytes()
    y.destroy()
    return if n == 8192 { 42 } else { 1 }
}
"""


@pytest.mark.parametrize("binding", CASES)
def test_independent_payload_fields(kova, binding):
    source = kova.source("pair.kova", program(binding))
    kova.run("run", "--verify-llvm", "--sanitize=mem", source, status=42)


@pytest.mark.parametrize("binding", CASES)
def test_payload_fields_can_alias(kova, binding):
    aliased = binding.replace("a, b", "a, a").replace("second: b", "second: a")
    errors = kova.diagnostics(kova.source("alias.kova", program(aliased)))
    assert {error["code"] for error in errors} == {"E0707"}, errors
    assert any("let n = y." in program(aliased).splitlines()[error["line"] - 1] for error in errors)


@pytest.mark.parametrize("pattern", ["Ok", "Err"])
def test_variant_paths_are_checked_separately(kova, pattern):
    # Keep a distinct row for each tag even when both payload layouts match.
    source = HEADER.replace("fn main", """
fn choose(a: ArenaMgr, b: ArenaMgr, success: bool) -> Result[(ArenaMgr, ArenaMgr), (ArenaMgr, ArenaMgr)] {
    if success { return Ok((a, b)) }
    return Err((a, a))
}

fn main""") + f"""
    let {pattern}((x, y)) = choose(a, b, {"true" if pattern == "Ok" else "false"}) else {{ return 1 }}
    x.destroy()
    let n = y.limit_bytes()
    y.destroy()
    return if n == 8192 {{ 42 }} else {{ 1 }}
}}
"""
    path = kova.source("variant.kova", source)
    if pattern == "Ok":
        kova.run("run", "--verify-llvm", "--sanitize=mem", path, status=42)
    else:
        errors = kova.diagnostics(path)
        assert {e["code"] for e in errors} == {"E0707"}, errors
