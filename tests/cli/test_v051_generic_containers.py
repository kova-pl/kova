"""Exercise initialized ownership in Vec[Pair[Ticket]] through native LLVM."""
import json
import subprocess

import pytest


HEADER = """import std.collections.{Vec}
@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) -> void { println(f"drop {self.id}") }
}
struct Pair[T] { a: T, b: T }
fn pair(n: i64) -> Pair[Ticket] {
    return Pair[Ticket] { a: Ticket { id: n }, b: Ticket { id: n + 1 } }
}
"""


def run_native(kova, opt, body, expected):
    source = kova.source("main.kova", HEADER + body)
    binary = kova.directory / "program"
    kova.run("build", source, f"--opt={opt}", "--backend=llvm", "--verify-llvm", "-o", binary)
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 42, result
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize("opt", [0, 2])
def test_remove_clear_reuse(kova, opt):
    # Growth must transfer the initialized prefix without dropping anything.
    remaining = [f"drop {i}" for i in reversed(range(20)) if i not in (6, 7)]
    run_native(kova, opt, """
fn main() -> i64 {
    let mut rows = Vec[Pair[Ticket]].new()
    assert(rows.pop().is_none())
    assert(rows.remove(0).is_none())
    let mut n: i64 = 0
    while n < 20 {
        rows.push(pair(n))
        n += 2
    }
    println("moved")
    let Some(move item) = rows.remove(3) else { return 1 }
    assert(item.a.id == 6)
    let Some(next) = rows.get(3) else { return 2 }
    assert(next[0].b.id == 9)
    println("clear")
    let cap = rows.capacity()
    rows.clear()
    assert(rows.capacity() == cap)
    assert(rows.len() == 0)
    println("again")
    rows.push(pair(20))
    return 42
}
""", ["moved", "clear", *remaining, "again", "drop 7", "drop 6", "drop 21", "drop 20"])


@pytest.mark.parametrize("opt", [0, 2])
def test_rejection_preserves_owners(kova, opt):
    run_native(kova, opt, """
fn fill() -> Result[Vec[Pair[Ticket]], i64] {
    let mut rows = Vec[Pair[Ticket]].with_capacity(1)
    rows.push(pair(0))
    rows.push_reserved(pair(2)) catch rejected {
        assert(rejected.value.a.id == 2)
        assert(rows.len() == 1)
        println("reject")
        return Err(42)
    }
    return Ok(move rows)
}
fn main() -> i64 {
    let fail = Vec[Pair[Ticket]].try_with_capacity(-1)
    assert(fail.is_err())
    let out = fill() catch n { println("done"); return n }
    return 1
}
""", ["reject", "drop 3", "drop 2", "drop 1", "drop 0", "done"])


@pytest.mark.parametrize("opt", [0, 2])
def test_pop_nested_vec_owns_its_buffer(kova, opt):
    run_native(kova, opt, """
fn tickets(n: i64) -> Vec[Ticket] {
    let mut items = Vec[Ticket].new()
    items.push(Ticket { id: n })
    items.push(Ticket { id: n + 1 })
    return move items
}
fn main() -> i64 {
    let mut rows = Vec[Pair[Vec[Ticket]]].new()
    rows.push(Pair[Vec[Ticket]] { a: tickets(0), b: tickets(2) })
    rows.push(Pair[Vec[Ticket]] { a: tickets(4), b: tickets(6) })
    let Some(move item) = rows.pop() else { return 1 }
    println("clear")
    rows.clear()
    println("end")
    return 42
}
""", ["clear", "drop 3", "drop 2", "drop 1", "drop 0",
      "end", "drop 7", "drop 6", "drop 5", "drop 4"])


@pytest.mark.parametrize(("body", "anchor", "code"), [
    ("let copied = rows.index_get(0)\nreturn copied.a.id", "rows.index_get", "E0713"),
    ("let copied = rows[0]\nreturn copied.a.id", "rows[0]", "E0713"),
    ("let borrowed = rows.as_slice()\nrows.push(pair(2))\nreturn borrowed[0].a.id",
     "rows.push(pair(2))", "E0712"),
    ("let p = pair(2)\nrows.push(move p)\nreturn p.a.id", "return p.a", "E0208"),
])
def test_reject_owned_element_misuse(kova, body, anchor, code):
    program = HEADER + """
fn main() -> i64 {
    let mut rows = Vec[Pair[Ticket]].new()
    rows.push(pair(0))
""" + body + "\n}\n"
    source = kova.source("main.kova", program)
    binary = kova.directory / "program"
    line = program[:program.index(anchor)].count("\n") + 1
    build = kova.run("build", source, "--format=json", "-o", binary, status=1)
    assert not binary.exists()
    for diagnostics in (kova.diagnostics(source), json.loads(build.stdout)["diagnostics"]):
        assert [(d["code"], d["line"]) for d in diagnostics] == [(code, line)]
