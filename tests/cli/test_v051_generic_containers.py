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


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize(("setup", "first"), [
    ("", "ticket(2)?"),
    ("let owned = ticket(2)?", "move owned"),
])
def test_partial_record_drops_only_initialized_fields(kova, opt, setup, first):
    body = """
fn ticket(n: i64) -> Result[Ticket, i64] {
    println(f"init {n}")
    if n == 3 { return Err(42) }
    return Ok(Ticket { id: n })
}
fn fill() -> Result[Vec[Pair[Ticket]], i64] {
    let mut rows = Vec[Pair[Ticket]].with_capacity(1)
    rows.push(Pair[Ticket] { a: ticket(0)?, b: ticket(1)? })
    SETUP
    rows.push(Pair[Ticket] { a: FIRST, b: ticket(3)? })
    return Ok(move rows)
}
fn main() -> i64 {
    let out = fill() catch n { println("done"); return n }
    return 1
}
"""
    run_native(kova, opt, body.replace("SETUP", setup).replace("FIRST", first), [
        "init 0", "init 1", "init 2", "init 3", "drop 2", "drop 1", "drop 0", "done",
    ])


@pytest.mark.parametrize(("attribute", "tail", "error"), [
    ("", "1", None),
    ("", "maybe()?", "E0238"),
    ("@io", "maybe()?", None),
])
def test_partial_record_drop_effects(kova, attribute, tail, error):
    program = HEADER + f"""
struct Row[T] {{ item: T, index: i64 }}
fn maybe() -> Result[i64, i64] {{ return Err(42) }}
{attribute}
pub fn pass(move input: Ticket) -> Result[Row[Ticket], i64] {{
    return Ok(Row[Ticket] {{ item: move input, index: {tail} }})
}}
fn main() -> i64 {{ return 42 }}
"""
    source = kova.source("main.kova", program)
    if error is None:
        kova.run("check", source)
    else:
        diagnostics = kova.diagnostics(source)
        line = program[:program.index("pub fn pass")].count("\n") + 1
        assert [(d["code"], d["line"]) for d in diagnostics] == [(error, line)]
        assert "pass -> drop -> println" in diagnostics[0]["message"]


def test_partial_record_with_non_owning_tail(kova):
    run_native(kova, 0, """
struct Row[T] { item: T, index: i64 }
fn maybe() -> Result[i64, i64] { return Err(42) }
@io
pub fn pass(move input: Ticket) -> Result[Row[Ticket], i64] {
    return Ok(Row[Ticket] { item: move input, index: maybe()? })
}
fn main() -> i64 {
    let out = pass(Ticket { id: 9 }) catch n { println("done"); return n }
    return 1
}
""", ["drop 9", "done"])


@pytest.mark.parametrize("fallible", [False, True])
def test_partial_record_allocating_drop(kova, fallible):
    tail = "maybe()?" if fallible else "1"
    program = f"""
@unique
struct Ticket {{ id: i64 }}
impl Drop for Ticket {{
    fn drop(move self) -> void {{ let _text = f"drop {{self.id}}" }}
}}
struct Row[T] {{ item: T, index: i64 }}
@no_alloc
fn maybe() -> Result[i64, i64] {{ return Err(42) }}
@no_alloc
fn pass(move input: Ticket) -> Result[Row[Ticket], i64] {{
    return Ok(Row[Ticket] {{ item: move input, index: {tail} }})
}}
"""
    source = kova.source("main.kova", program)
    if not fallible:
        kova.run("check", source)
    else:
        diagnostics = kova.diagnostics(source)
        line = program[:program.index("return Ok(Row")].count("\n") + 1
        assert [(d["code"], d["line"]) for d in diagnostics] == [("E0219", line)]
        assert "drop -> format a template" in diagnostics[0]["message"]


@pytest.mark.parametrize("override", ["Ticket { id: 7 }", "maybe()?"])
def test_owned_spread_cannot_discard_initialized_fields(kova, override):
    program = HEADER + f"""
fn maybe() -> Result[Ticket, i64] {{ return Err(42) }}
fn fill() -> Result[Vec[Pair[Ticket]], i64] {{
    let mut rows = Vec[Pair[Ticket]].new()
    rows.push(Pair[Ticket] {{ a: {override}, ..pair(4) }})
    return Ok(move rows)
}}
fn main() -> i64 {{
    let rows = fill() catch n {{ return n }}
    return rows.len()
}}
"""
    source = kova.source("main.kova", program)
    line = program[:program.index("..pair")].count("\n") + 1
    binary = kova.directory / "program"
    build = kova.run("build", source, "--format=json", "-o", binary, status=1)
    assert not binary.exists()
    for diagnostics in (kova.diagnostics(source), json.loads(build.stdout)["diagnostics"]):
        assert [(d["code"], d["line"]) for d in diagnostics] == [("E0713", line)]
        assert "let mut" in diagnostics[0]["message"]


@pytest.mark.parametrize("opt", [0, 2])
def test_explicit_owned_replacement_and_copy_spread(kova, opt):
    run_native(kova, opt, """
fn ticket(n: i64) -> Result[Ticket, i64] {
    if n == 3 { return Err(3) }
    return Ok(Ticket { id: n })
}
fn replace(n: i64) -> Result[Pair[Ticket], i64] {
    let mut row = pair(4)
    row.a = ticket(n)?
    return Ok(move row)
}
fn main() -> i64 {
    let base = Pair[i64] { a: 3, b: 42 }
    let copy = Pair[i64] { a: 8, ..base }
    assert(base.a == 3)
    let failed = replace(base.a)
    assert(failed.is_err())
    println("ok")
    let row = replace(copy.a) catch { return 1 }
    let whole = Pair[Ticket] { ..move row }
    assert(whole.a.id == 8)
    assert(whole.b.id == 5)
    println("end")
    return copy.b
}
""", ["drop 5", "drop 4", "ok", "drop 4", "end", "drop 5", "drop 8"])
