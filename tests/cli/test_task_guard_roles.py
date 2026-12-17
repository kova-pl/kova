"""Structured lending authority comes from the guard, including through adapters."""

import pytest

from bundled_sdk import stage_sdk
from tests.v051_baseline.cases import SCOPED


def client(name, implementation):
    return "package client\n" + SCOPED.replace("TaskMgr, scope,", "TaskMgr, TaskScope, SpawnErr, scope,").replace(
        "fn main()", f"""
@scoped(callback)
fn {name}[T](pool: TaskMgr, until: Deadline, callback: fn(TaskScope) -> T) -> Result[T, SpawnErr] {{
    {implementation}
}}

fn main()"""
    ).replace("scope[i64](manager", f"{name}[i64](manager")


def test_user_forwarder_preserves_guard(kova):
    source = kova.source("adapter.kova", client("run_children", "return scope[T](pool, until, callback)"))
    kova.run("check", source)
    run = kova.run("run", source, "--verify-llvm", status=42)
    assert run.stdout.decode().splitlines() == ["read 42", "child released", "drained"]


@pytest.mark.parametrize("implementation", [
    "return Ok(callback(TaskScope.new(pool, until)))",
    """let children = TaskScope.new(pool, until)
    let result = callback(children)
    let _ = children.join().is_ok()
    return Ok(move result)""",
    """return scope[T](pool, until, |real| {
        return callback(TaskScope.new(pool, until))
    })""",
])
def test_scoped_annotation_and_name_cannot_forge_a_guard(kova, implementation):
    text = client("with_task_scope", implementation)
    text = text.replace("@scoped(callback)", "struct Fake {}\nimpl Fake {\n@scoped(callback)")
    text = text.replace("fn main()", "}\nfn main()").replace("= with_task_scope[i64]", "= Fake.with_task_scope[i64]")
    source = kova.source("fake.kova", text)
    errors = kova.diagnostics(source)
    assert any(error["code"] == "E0712" and error["file"].endswith("fake.kova") for error in errors), errors


@pytest.mark.parametrize("old,new", [
    ("register_scope_cleanup(guard)", "register_scope_cleanup(handle)"),
    ("drain_and_destroy_scope(context_address)", "drain_and_destroy_scope(0)"),
    ("keel_vthread_scope_destroy(guard.scope)", "keel_vthread_scope_cancel(guard.scope)"),
    ("keel_cleanup_pop(guard)", "keel_cleanup_pop(handle)"),
])
def test_even_bundled_code_requires_a_drain(kova, monkeypatch, old, new):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    kova.executable = binary
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    task = std / "task/task.kova"
    source = task.read_text()
    assert source.count(old) == 1
    task.write_text(source.replace(old, new))
    errors = kova.diagnostics(kova.source("consumer.kova", SCOPED))
    assert any(error["code"] == "E0943" and error["file"].endswith("task.kova") for error in errors), errors


def test_private_protocol_renames_do_not_change_lending(kova, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    kova.executable = binary
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    task = std / "task/task.kova"
    source = task.read_text()
    for old, new in (
        ("with_task_scope", "run_guarded"),
        ("register_scope_cleanup", "install_guard"),
        ("drain_and_destroy_scope", "finish_group"),
    ):
        assert old in source
        source = source.replace(old, new)
    task.write_text(source)
    kova.run("check", kova.source("renamed.kova", SCOPED))
