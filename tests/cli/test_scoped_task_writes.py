"""Exclusive captures must refer to the original place through a drained scope."""

import os
import subprocess
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler


HEADER = """import std.task.{TaskMgr, TaskScope, scope}
import std.time.{Deadline}
extern "C" fn kova_pal_debug_thread_id() -> u64
struct Pair { left: i64, right: i64 }
fn main() -> i64 {
    let pool = TaskMgr.isolated(2, 0)
    defer pool.destroy()
    let owner = unsafe { kova_pal_debug_thread_id() }
"""
FIELD = HEADER + """    let mut pair = Pair { left: 0, right: 1 }
    let answer = scope[i64](pool, Deadline.none(), |group| {
        assert(group.spawn(move || {
            assert(unsafe { kova_pal_debug_thread_id() } != owner)
            pair.left = 19
        }).is_ok())
        assert(group.spawn(move || {
            assert(unsafe { kova_pal_debug_thread_id() } != owner)
            pair.right += 22
        }).is_ok())
        return 0
    })
    let ok = answer catch { return 1 }
    return pair.left + pair.right + ok
}
"""


def native(tmp_path, code, opt):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = compiler.source("write.kova", code)
    compiler.run("check", source)
    binary = tmp_path / "write"
    compiler.run("build", source, "--backend=llvm", "--verify-llvm", f"--opt={opt}", "-o", binary)
    for _ in range(8):
        result = subprocess.run([binary], cwd=tmp_path, capture_output=True, timeout=10)
        assert result.returncode == 42, result


@pytest.mark.parametrize("opt", [0, 2])
def test_scoped_field_writeback(tmp_path, opt):
    native(tmp_path, FIELD, opt)


def rejected(tmp_path, code):
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = compiler.source("reject.kova", code)
    diagnostics = compiler.diagnostics(source)
    assert any(d["code"] in {"E0203", "E0712", "E0905"} for d in diagnostics), diagnostics
    compiler.run("build", source, "-o", "reject", status=1)


@pytest.mark.parametrize("old,new", [
    ("pair.right +=", "pair.left +="),
    ("return 0", "return pair.left"),
    ("pair.right += 22", "pair.right += pair.left"),
    ("pair.left = 19", "pair = Pair { left: 19, right: 0 }"),
    ("group.spawn", "pool.spawn"),
    ("let mut pair", "let pair"),
    ("group.spawn", "alias.spawn"),
    ("assert(group.spawn(move || {", "for i in 0..2 { assert(group.spawn(move || {"),
])
def test_no_field_authority(tmp_path, old, new):
    text = FIELD.replace(old, new)
    if "alias" in new:
        text = text.replace("|group| {", "|group| {\n        let alias = group")
    if "for i" in new:
        text = text.replace("}).is_ok())", "}).is_ok()) }")
    rejected(tmp_path, text)
