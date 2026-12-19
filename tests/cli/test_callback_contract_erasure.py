"""The worker contract belongs to the declaration, even in ordinary packages."""

import pytest


PROVIDER = """
@BOUND(action)
fn dispatch(action: fn() -> i64) -> i64 { return action() }
"""


@pytest.mark.parametrize("bound", ["callback_sync", "callback_send", "scoped"])
@pytest.mark.parametrize("body", [
    "let indirect = dispatch\n    return indirect(|| { return 42 })",
    "let indirect: fn(fn() -> i64) -> i64 = dispatch\n    return indirect(|| { return 42 })",
    "return relay(dispatch)",
])
def test_worker_contract_cannot_be_erased(kova, bound, body):
    program = PROVIDER.replace("BOUND", bound) + """
fn relay(op: fn(fn() -> i64) -> i64) -> i64 { return op(|| { return 42 }) }
fn main() -> i64 {
    BODY
}
""".replace("BODY", body)
    errors = kova.diagnostics(kova.source("erased.kova", program))
    assert any(d["code"] == "E0905" and "direct call" in d["message"] for d in errors), errors


@pytest.mark.parametrize("name", ["par_map_into", "par3", "run_chunks", "__scope_workers"])
def test_unrelated_same_name_is_first_class(kova, name):
    source = kova.source("ordinary.kova", """
fn NAME(action: fn() -> i64) -> i64 { return action() }
fn main() {
    let invoke: fn(fn() -> i64) -> i64 = NAME
    assert_eq(invoke(|| { return 42 }), 42)
}
""".replace("NAME", name))
    kova.run("run", source, "--verify-llvm")
