"""Regression tests for explicit drop, builtin.drop_in_place, builtin.forget, and builtin.unreachable lowering."""

from __future__ import annotations

import re
import sys
from pathlib import Path

if __package__:
    from .test_pipeline import Case
else:
    _DIR = str(Path(__file__).resolve().parent)
    if _DIR not in sys.path:
        sys.path.insert(0, _DIR)
    from test_pipeline import Case


class BuiltinDropUnreachableTests(Case):
    RESOURCE = """
@unique
struct Ticket { n: i64 }
impl Drop for Ticket { fn drop(move self) -> void { println(f"drop:{self.n}") } }
struct Pair { first: Ticket, second: Ticket }
"""

    def assert_output(self, body: str, expected: list[str]) -> None:
        run, _ = self.build_and_run(self.source("builtin_drop_unreachable.kova", self.RESOURCE + body))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), expected)

    def test_explicit_drop_and_drop_in_place_respect_move_and_drop_flags(self) -> None:
        self.assert_output("""
fn conditional(flag: bool, id: i64) {
    let t = Ticket { n: id }
    if flag {
        builtin.drop_in_place[Ticket](move t)
        println(f"after_if:{id}")
    }
    println(f"end:{id}")
}

fn main() {
    let a = Ticket { n: 1 }
    drop(move a)
    println("after_drop")
    let b = Ticket { n: 2 }
    builtin.drop_in_place[Ticket](move b)
    println("after_dip")
    conditional(true, 3)
    conditional(false, 4)
}
""", [
            "drop:1",
            "after_drop",
            "drop:2",
            "after_dip",
            "drop:3",
            "after_if:3",
            "end:3",
            "end:4",
            "drop:4",
        ])

    def test_drop_and_drop_in_place_evaluate_side_effects_once(self) -> None:
        self.assert_output("""
fn make_pair(base: i64) -> Pair {
    println(f"make:{base}")
    return Pair { first: Ticket { n: base }, second: Ticket { n: base + 1 } }
}

fn make_plain(v: i64) -> i64 {
    println(f"plain:{v}")
    return v
}

fn main() {
    drop(make_pair(10))
    println("mid")
    builtin.drop_in_place[Pair](make_pair(20))
    drop(make_plain(30))
    builtin.drop_in_place[i64](make_plain(40))
    println("done")
}
""", [
            "make:10",
            "drop:11",
            "drop:10",
            "mid",
            "make:20",
            "drop:21",
            "drop:20",
            "plain:30",
            "plain:40",
            "done",
        ])

    def test_builtin_forget_consumes_without_calling_drop(self) -> None:
        self.assert_output("""
fn make_ticket(id: i64) -> Ticket {
    println(f"make:{id}")
    return Ticket { n: id }
}

fn maybe_forget(flag: bool, id: i64) {
    let t = Ticket { n: id }
    if flag {
        builtin.forget(move t)
    }
    println(f"leave:{id}")
}

fn main() {
    let a = Ticket { n: 1 }
    builtin.forget(move a)
    builtin.forget(make_ticket(2))
    maybe_forget(true, 3)
    maybe_forget(false, 4)
    println("done")
}
""", [
            "make:2",
            "leave:3",
            "leave:4",
            "drop:4",
            "done",
        ])

    def test_builtin_unreachable_terminates_block_and_skips_dead_statements(self) -> None:
        source = self.source("unreachable.kova", """
fn dead_marker() -> i64 {
    println("never_reached")
    return 99
}

fn guarded(flag: bool) -> i64 {
    if flag {
        return 42
    }
    builtin.unreachable()
    let _ = dead_marker()
    return 77
}

fn main() {
    println(f"{guarded(true)}")
}
""")
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["42"])

        ir = self.emit_llvm(source, level=0)
        m = re.search(r"define\b[^\n]*guarded[^\n]*\{(?P<body>.*?)\n\}", ir, re.DOTALL)
        self.assertIsNotNone(m, ir)
        body = m.group("body")
        self.assertIn("unreachable", body)
        self.assertNotIn("dead_marker", body)
        self.assertNotIn("ret i64 77", body)
