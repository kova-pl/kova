"""Irrefutable tuple lets transfer the consumed owner's cleanup to its fields."""

import pytest


ITEM = """@unique
struct Item { n: i64 }
impl Drop for Item { fn drop(move self) { println(f"drop {self.n}") } }
"""


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("pattern", ["(value, number)", "((value, number))", "(move value, number)"])
def test_tuple_catch_cleanup(kova, pattern, opt):
    program = ITEM + """
fn pair(fail: bool) -> Result[(Item, i64), i64] {
    if fail { return Err(7) }
    return Ok((Item { n: 19 }, 23))
}
fn unpack(fail: bool) -> i64 {
    let result = pair(fail)
    let PATTERN = result catch code { return code }
    return value.n + number
}
fn main() {
    assert_eq(unpack(true), 7)
    assert_eq(unpack(false), 42)
}
"""
    source = kova.source("unpack.kova", program.replace("PATTERN", pattern))
    result = kova.run("run", source, f"--opt={opt}", "--verify-llvm")
    assert result.stdout.splitlines() == [b"drop 19"]


def test_tuple_mutable_transfer_and_distinct_discards(kova):
    source = kova.source("parts.kova", ITEM + """
fn unpack() -> Item {
    let pair = (Item { n: 1 }, Item { n: 2 }, Item { n: 3 })
    let (_, mut item, _) = pair
    item.n = 4
    return move item
}
fn main() {
    let item = unpack()
    assert_eq(item.n, 4)
}
""")
    result = kova.run("run", source, "--verify-llvm")
    assert sorted(result.stdout.splitlines()) == [b"drop 1", b"drop 3", b"drop 4"]
    assert result.stdout.splitlines()[-1] == b"drop 4"


def test_borrowed_tuple_cannot_be_consumed(kova):
    source = kova.source("borrowed.kova", ITEM + """
fn unpack(pair: (Item, i64)) -> i64 {
    let (item, n) = pair
    return item.n + n
}
fn main() {}
""")
    errors = kova.diagnostics(source)
    assert any(error["code"] == "E0713" for error in errors), errors


def test_nested_pattern_cannot_lose_an_owner(kova):
    source = kova.source("residual.kova", ITEM + """
fn main() {
    let pair = ((Item { n: 1 }, Item { n: 2 }), 3)
    let ((_, other), n) = pair
    assert_eq(other.n + n, 5)
}
""")
    errors = kova.diagnostics(source)
    assert any(error["code"] == "E0713" and "owned payload" in error["message"] for error in errors), errors
