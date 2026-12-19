"""Drop is synchronous even in unconstrained callers and on unused types."""

import pytest


HEADER = """@unique
struct Resource { value: i64 }
"""


@pytest.mark.parametrize("setup,operation,reason", [
    ("", "let n = select { tick_ns(0) => 0 }", "select"),
    ('extern "C" fn unknown_foreign()', "unsafe { unknown_foreign() }", "unknown_foreign"),
    ('extern "C" fn keel_coro_yield()\nfn helper() { unsafe { keel_coro_yield() } }',
     "helper()", "helper -> keel_coro_yield"),
])
@pytest.mark.parametrize("use", ["", "let x = Resource { value: 42 }"])
def test_drop_rejects_suspension_at_definition(kova, setup, operation, reason, use):
    text = setup + "\n" + HEADER + f"""impl Drop for Resource {{
    fn drop(move self) {{ {operation} }}
}}
fn main() {{ {use} }}
"""
    source = kova.source("case.kova", text)
    [error] = kova.diagnostics(source)
    assert error["code"] == "E0220"
    assert error["line"] == text[:text.index("fn drop")].count("\n") + 1
    assert "Drop must be synchronous" in error["message"] and reason in error["message"]
    kova.run("build", source, "--verify-llvm", "-o", "out", status=1)


def test_drop_checks_only_canonical_destructor(kova):
    source = kova.source("case.kova", HEADER + """
impl Drop for Resource { fn drop(move self) { println("disposed") } }
struct Other { n: i64 }
impl Other { fn drop(self) { let n = select { tick_ns(0) => 0 } } }
fn main() { let x = Resource { value: 42 } }
""")
    assert kova.run("run", source).stdout == b"disposed\n"


def test_check_public_helper_source_without_relaxing_public_contract(kova):
    helper = 'pub fn helper() { let answer = 42 }'
    source = kova.source("public.kova", HEADER + helper + """
impl Drop for Resource { fn drop(move self) { helper() } }
fn main() { let x = Resource { value: 42 } }
""")
    kova.run("check", source)
    bad = kova.source("public_bad.kova", helper + """
@no_suspend
fn caller() { helper() }
fn main() {}
""")
    [error] = kova.diagnostics(bad)
    assert error["code"] == "E0220" and "helper" in error["message"], error


@pytest.mark.parametrize("operation", ["pause()", "let n = select { tick_ns(0) => 0 }"])
def test_unused_generic_destructor_cannot_suspend(kova, operation):
    source = kova.source("generic.kova", """
extern "C" fn keel_coro_yield()
fn pause() { unsafe { keel_coro_yield() } }
@unique
struct Holder[T] { value: T }
impl[T] Drop for Holder[T] { fn drop(move self) { OPERATION } }
fn main() {}
""".replace("OPERATION", operation))
    [error] = kova.diagnostics(source)
    assert error["code"] == "E0220" and "Drop must be synchronous" in error["message"], error
