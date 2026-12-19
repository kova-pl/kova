"""Callback capabilities are checked at the argument and capture boundaries."""

import pytest


@pytest.mark.parametrize("site", ["trait", "impl", "generic_impl"])
def test_trait_erasure_cannot_hide_callback_requirements(kova, site):
    attr = "@callback_sync(job)"
    source = f"""
trait Host {{
    {attr if site == "trait" else ""}
    fn apply(self, job: fn() -> i64) -> i64
}}
struct Runner[T] {{ item: T }}
{"impl[T] Host for Runner[T]" if site == "generic_impl" else "impl Host for Runner[i64]"} {{
    {attr if site != "trait" else ""}
    fn apply(self, job: fn() -> i64) -> i64 {{ return job() }}
}}
fn main() {{}}
"""
    errors = kova.diagnostics(kova.source("trait.kova", source))
    assert any(e["code"] == "E0905" and "trait methods" in e["message"] for e in errors), errors


def test_inline_qualifier_and_synthetic_metadata_have_no_declaration_layout(kova):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/hooks.kova", """package hooks
@io
@callback_sync(transform)
pub fn apply(n: i64, transform: @no_suspend fn(i64) -> i64) -> i64 {
    return transform(n)
}
""")
    assert b"W0921" not in kova.run("check", library).stderr
    metadata = kova.run("check", library, "--emit-bmeta").stdout
    (kova.directory / "hooks.bmeta").write_bytes(metadata)
    (kova.directory / library).unlink()
    consumer = kova.source("main.kova", """import hooks.{apply}
@io
fn main() -> i64 { return apply(5, |n| { return n }) }
""")
    assert b"W0921" not in kova.run("check", consumer).stderr
    declaration = kova.source("layout.kova", "@no_suspend fn f() {}\n")
    assert b"E0921" in kova.run("check", declaration, status=1).stderr


@pytest.mark.parametrize("contract", ["callback_sync", "callback_send"])
@pytest.mark.parametrize("params", ["", "n", "missing", "f,f", "f g", ",f", "f,"])
def test_callback_contract_rejects_invalid_parameters(kova, contract, params):
    code = f"""
@{contract}({params})
fn dispatch(n: i64, f: fn() -> void, g: fn() -> void) {{}}
fn main() {{}}
"""
    errors = kova.diagnostics(kova.source("parameters.kova", code))
    assert any(e["code"] == "E0905" and contract in e["message"] for e in errors), errors


WRAPPER = """
@callback_sync(cb)
@io
fn invoke[T](n: T, cb: fn(T) -> i64) -> i64 { return cb(n) }

@callback_sync(f)
@io
fn relay(f: fn(i64) -> i64, g: fn(i64) -> i64) -> i64 {
    return invoke[i64](42, EXPR)
}

fn identity(n: i64) -> i64 { return n }
@io
fn main() -> i64 { return relay(identity, identity) }
"""


@pytest.mark.parametrize("expr", ["f", "|v| { return f(v) }"])
def test_relay_preserves_exact_boundary_through_direct_and_wrapped_calls(kova, expr):
    code = WRAPPER.replace("EXPR", expr)
    kova.run("check", kova.source("good.kova", code))
    for invalid in (code.replace("sync(f)", "sync(g)"), code.replace("sync(f)", "send(f)")):
        errors = kova.diagnostics(kova.source("bad.kova", invalid))
        assert any(e["code"] == "E0905" and "requires Sync" in e["message"] for e in errors), errors


@pytest.mark.parametrize("generic", [False, True])
def test_method_reports_the_unproved_capture_type(kova, generic):
    code = f"""
@thread_bound
struct Owner {{ value: i64 }}
struct Receiver {{ value: i64 }}
impl Receiver {{
    @callback_sync(work)
    @io
    fn invoke{"[T]" if generic else ""}(self, {"arg: T, " if generic else ""}work: fn() -> i64) -> i64 {{
        return self.value + work()
    }}
}}
@io
fn main() -> i64 {{
    let dst = Owner {{ value: 1 }}
    let r = Receiver {{ value: 2 }}
    return r.invoke{"[i64](1, " if generic else "("}|| {{ return dst.value }})
}}
"""
    errors = kova.diagnostics(kova.source("method.kova", code))
    assert any(e["code"] == "E0905" and "Owner" in e["message"] for e in errors), errors
    kova.run("check", kova.source("positive.kova", code.replace("@thread_bound", "")))


@pytest.mark.parametrize("expr", ["f", "|v| { return f(v) }"])
def test_shadow_does_not_inherit_parameter_evidence(kova, expr):
    code = WRAPPER.replace("EXPR", expr).replace(
        "return invoke[i64](42, " + expr + ")",
        "if true {\n        let f = g\n        return invoke[i64](42, " + expr + ")\n    }\n    return 0",
    )
    errors = kova.diagnostics(kova.source("shadow.kova", code))
    assert any(e["code"] == "E0905" and "requires Sync" in e["message"] for e in errors), errors


@pytest.mark.parametrize("expr", ["job", "move || { job() }"])
def test_send_alone_does_not_extend_callback_lifetime(kova, expr):
    code = f"""
import std.task.{{TaskMgr}}
@callback_send(job)
@io
pub fn launch(manager: TaskMgr, job: fn() -> void) {{
    manager.spawn({expr}) catch {{ return }}
}}
fn main() {{}}
"""
    errors = kova.diagnostics(kova.source("detached.kova", code))
    assert any(e["code"] == "E0905" and "spawn" in e["message"] and "Send" in e["message"]
               for e in errors), errors


def test_repeatable_submission_requires_sync_even_when_joined(kova):
    code = """
import std.time.{Deadline}
import std.task.{TaskMgr, scope}
@scoped(job)
@callback_sync(job)
@io
pub fn dispatch(manager: TaskMgr, job: fn() -> void) {
    scope[void](manager, Deadline.none(), |children| {
        for _ in 0..2 {
            children.spawn(move || { job() }) catch { return }
        }
    }) catch { return }
}
fn main() {}
"""
    kova.run("check", kova.source("sync.kova", code))
    errors = kova.diagnostics(kova.source("send.kova", code.replace("callback_sync", "callback_send")))
    assert any(e["code"] == "E0905" and "Sync" in e["message"] for e in errors), errors


@pytest.mark.parametrize("owner", ["TaskMgr", "TaskScope", "LimitMgr", "SpawnPermit"])
def test_same_named_methods_do_not_select_the_task_abi(kova, owner):
    method = "spawn_with_permit" if owner == "SpawnPermit" else "spawn"
    code = f"""package std.task
struct {owner} {{ value: i64 }}
impl {owner} {{
    fn {method}(self, n: i64) -> i64 {{ return self.value + n }}
}}
fn main() -> i64 {{
    let manager = {owner} {{ value: 40 }}
    return manager.{method}(2)
}}
"""
    kova.run("check", kova.source("same_name.kova", code))
