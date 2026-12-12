"""Run with KOVA_BIN set to the Stage-1 compiler."""

from pathlib import Path

import pytest

from test_stdlib_internal_visibility import kova


@pytest.mark.parametrize("source", ["examples/backend_service/main.kova", "tests/pass/managers_traits.kova"])
def test_spawn_entry_call_sites_check(kova, source):
    kova.run("check", Path(__file__).resolve().parents[2] / source)


@pytest.mark.parametrize(("call", "code"), [
    ("manager.spawn(1, 2)", "E0202"),
    ("manager.__spawn_entry(1, 2)", "E0925"),
    ("scope.__spawn_entry(1, 2)", "E0925"),
])
def test_raw_spawn_is_not_public(kova, call, code):
    source = kova.source("spawn.kova", f"""import std.time.{{Deadline}}
import std.task.{{TaskMgr, TaskScope}}
fn main() -> i64 {{
    let manager = TaskMgr.new(1)
    let scope = TaskScope.new(manager, Deadline.none())
    let _ = {call}
    return 0
}}
""")
    assert code in {diagnostic["code"] for diagnostic in kova.diagnostics(source)}
