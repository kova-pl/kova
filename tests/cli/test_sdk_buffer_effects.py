"""An SDK allocator's I/O effect must not depend on which import registered it."""

import pytest


@pytest.mark.parametrize("other", ["std.text.{contains}", "std.alloc.{Layout}"])
@pytest.mark.parametrize("other_first", [True, False])
def test_vec_growth_and_drop_are_local(kova, other, other_first):
    imports = [f"import {other}", "import std.collections.{Vec}"]
    if not other_first:
        imports.reverse()
    source = kova.source("buffer.kova", "\n".join(imports) + """
pub fn local() -> i64 {
    let mut xs = Vec[i64].new()
    defer xs.drop()
    xs.push(42)
    return xs[0]
}
fn main() -> i64 { return local() }
""")
    kova.run("run", source, "--verify-llvm", status=42)


BYTES = """import std.bytes.{Bytes}
pub fn local() -> i64 {
    let bytes = Bytes.try_with_capacity(64) catch { return 0 }
    return bytes.capacity()
}
fn main() -> i64 { return 0 }
"""


def test_bytes_zeroing_requires_no_io(kova):
    kova.run("check", kova.source("bytes.kova", BYTES))


@pytest.mark.parametrize("annotation, code", [("@no_alloc", "E0219"), ("@pure", "E0209")])
def test_no_io_does_not_promote_purity_or_allocation(kova, annotation, code):
    source = kova.source("strict.kova", BYTES.replace("pub fn", annotation + "\npub fn"))
    errors = kova.diagnostics(source)
    assert any(e["code"] == code and "try_with_capacity" in e["message"] for e in errors), errors


@pytest.mark.parametrize("package, symbol, signature, call", [
    ("std.text", "free", "(p: i64)", "free(p)"),
    ("std.alloc", "malloc", "(n: i64) -> i64", "malloc(p)"),
    ("std.bytes", "memset", "(p: i64, b: i32, n: i64) -> i64", "memset(p, 0, 1)"),
])
def test_user_extern_has_no_sdk_privileges(kova, package, symbol, signature, call):
    source = kova.source("external.kova", f"""package {package}
extern "C" fn {symbol}{signature}
pub fn external(p: i64) {{ unsafe {{ {call} }} }}
fn main() {{}}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0238" and symbol in e["message"] for e in errors), errors


@pytest.mark.parametrize("module, symbol, signature, call", [
    ("std.collections.{Vec}", "free", "(p: i64)", "free(p)"),
    ("std.bytes.{Bytes}", "memset", "(p: i64, b: i32, n: i64) -> i64", "memset(p, 0, 1)"),
])
def test_application_redeclaration_does_not_inherit_sdk_effect(kova, module, symbol, signature, call):
    # The loader sees the SDK declaration first and interns both as one C symbol.
    source = kova.source("external.kova", f"""import {module}
extern "C" fn {symbol}{signature}
pub fn external(p: i64) {{ unsafe {{ {call} }} }}
fn main() {{}}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0238" and symbol in e["message"] for e in errors), errors
