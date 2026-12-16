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


PARTS = HEADER + """    let values: []mut i64 = [0, 0, 0, 1]
    let left = values[0..2]
    let right = values[2..4]
    let answer = scope[i64](pool, Deadline.none(), |group| {
        assert(group.spawn(move || {
            assert(unsafe { kova_pal_debug_thread_id() } != owner)
            left[0] = 12
            left[1] = 7
        }).is_ok())
        assert(group.spawn(move || {
            assert(unsafe { kova_pal_debug_thread_id() } != owner)
            right[0] = 20
            right[1] += 2
        }).is_ok())
        return 0
    })
    let ok = answer catch { return 1 }
    return values[0] + values[1] + values[2] + values[3] + ok
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_scoped_partition_writeback(tmp_path, opt):
    native(tmp_path, PARTS, opt)


@pytest.mark.parametrize("old,new", [
    ("values[2..4]", "values[1..4]"),
    ("values[2..4]", "values[0..2]"),
    ("return 0", "return values[0]"),
    ("return 0", "return right[0]"),
    ("right[0] = 20", "right[0] = left[0]"),
    ("let left =", "let mut left ="),
    ("let values:", "let mut values:"),
    ("let answer =", "let alias = left\n    let answer ="),
    ("let left =", "let alias = values\n    let left ="),
    ("let left =", "let from = 0\n    let left ="),
    ("group.spawn", "pool.spawn"),
])
def test_no_partition_authority(tmp_path, old, new):
    text = PARTS.replace(old, new)
    if "let from" in new:
        text = text.replace("[0..2]", "[from..2]")
    rejected(tmp_path, text)


def test_while_condition_cannot_resubmit_same_loan(tmp_path):
    text = FIELD.replace("assert(group.spawn", "while group.spawn").replace("}).is_ok())", "}).is_ok() { continue }")
    rejected(tmp_path, text)


@pytest.mark.parametrize("opt", [0, 2])
def test_scoped_nested_value_and_bool(tmp_path, opt):
    code = FIELD.replace("struct Pair { left: i64, right: i64 }",
                         "struct Leaf { value: i64 }\nstruct Pair { left: Leaf, right: bool }")
    code = code.replace("left: 0, right: 1", "left: Leaf { value: 0 }, right: false")
    code = code.replace("pair.left = 19", "pair.left = Leaf { value: 42 }")
    code = code.replace("pair.right += 22", "pair.right = true")
    code = code.replace("return pair.left + pair.right + ok", "assert(pair.right)\n    return pair.left.value + ok")
    native(tmp_path, code, opt)


@pytest.mark.parametrize("read", ["pair", "pair.left"])
def test_parent_cannot_forward_frozen_field(tmp_path, read):
    kind = "Pair" if read == "pair" else "i64"
    code = FIELD.replace("fn main", f"fn consume(x: {kind}) -> i64 {{ return 0 }}\nfn main")
    rejected(tmp_path, code.replace("        return 0", f"        return consume({read})"))


def test_body_alias_cannot_read_child_slice(tmp_path):
    rejected(tmp_path, PARTS.replace("        return 0", "        let alias = right\n        return alias[0]"))


@pytest.mark.parametrize("anchor", ["let answer =", "return values[0]"])
def test_partition_root_pin_cannot_cross_another_suspend(tmp_path, anchor):
    code = PARTS.replace("fn main", 'extern "C" fn keel_coro_yield()\nfn main')
    code = code.replace(anchor, "unsafe { keel_coro_yield() }\n    " + anchor)
    compiler = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = compiler.source("suspend.kova", code)
    diagnostics = compiler.diagnostics(source)
    assert any(d["code"] == "E0912" for d in diagnostics), diagnostics
    compiler.run("build", source, "-o", "reject", status=1)


FORWARDED = FIELD.replace(
    "fn main",
    "@no_suspend\nfn assign(v: i64, mut x: i64) { x = v }\n"
    "@no_suspend\nfn add(mut x: i64, v: i64) { x += v }\nfn main",
).replace("pair.left = 19", "assign(19, mut pair.left)").replace("pair.right += 22", "add(mut pair.right, 22)")


@pytest.mark.parametrize("opt", [0, 2])
def test_scoped_field_mut_argument(tmp_path, opt):
    native(tmp_path, FORWARDED, opt)


@pytest.mark.parametrize("old,new", [
    ("mut pair.right", "mut pair.left"),
    ("group.spawn", "pool.spawn"),
    ("@no_suspend\n", ""),
    ("add(mut pair.right, 22)", "add(mut pair.right, pair.left)"),
    ("        return 0", "        add(mut pair.left, 1)\n        return 0"),
])
def test_no_unproven_mut_argument(tmp_path, old, new):
    rejected(tmp_path, FORWARDED.replace(old, new))


def test_scoped_generic_record_and_mut_parameter(tmp_path):
    code = FIELD.replace("struct Pair { left: i64, right: i64 }",
                         "struct Pair[T] { left: T, right: T }\n"
                         "@no_suspend\nfn assign[T: Copy + Send](mut x: T, value: T) { x = value }")
    code = code.replace("= Pair {", "= Pair[i64] {")
    code = code.replace("pair.left = 19", "assign[i64](mut pair.left, 19)")
    code = code.replace("pair.right += 22", "assign[i64](mut pair.right, 23)")
    native(tmp_path, code, 2)
