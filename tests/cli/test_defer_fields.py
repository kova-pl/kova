"""Detached cleanup regions retain place paths until the final access."""

import subprocess

import pytest


SOURCE = """@unique
struct Item { n: i64 }
impl Drop for Item { fn drop(move self) { println(f"drop {self.n}") } }
struct Pair { a: Item, b: Item }
struct Envelope { pair: Pair }
fn observe(value: Pair) { println(f"pair {value.a.n}") }
fn main() -> i64 {
    let row = Envelope { pair: Pair { a: Item { n: 19 }, b: Item { n: 23 } } }
    CLEANUP
    let second = move row.pair.b
    return second.n + 19
}
"""


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("cleanup", [
    'defer { println(f"read {row.pair.a.n}") }',
    'defer { defer { println(f"read {row.pair.a.n}") } }',
])
def test_defer_allows_disjoint_move(kova, cleanup, opt):
    file = kova.source("ok.kova", SOURCE.replace("CLEANUP", cleanup))
    binary = kova.directory / "out"
    kova.run("build", file, f"--opt={opt}", "--verify-llvm", "-o", binary)
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 42, result
    assert sorted(result.stdout.splitlines()) == ["drop 19", "drop 23", "read 19"]
    assert result.stdout.index("read 19") < result.stdout.index("drop 19")


@pytest.mark.parametrize("cleanup", [
    'defer { println(f"read {row.pair.b.n}") }',
    'defer { observe(row.pair) }',
    'defer { println(f"read {row.pair.a.n} {row.pair.b.n}") }',
    'defer { defer { println(f"read {row.pair.b.n}") } }',
    'defer { println(f"read {row.pair.a.n}") }; defer { observe(row.pair) }',
])
def test_defer_rejects_overlapping_move(kova, cleanup):
    text = SOURCE.replace("CLEANUP", cleanup)
    errors = kova.diagnostics(kova.source("bad.kova", text))
    assert {e["code"] for e in errors} == {"E0208"}, errors
    assert any("active `defer`" in e["message"] and e["line"] == 10 for e in errors)
