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
