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

    def test_explicit_drop_emits_glue_beyond_sixteen_nested_unique_aggregates(self) -> None:
        layers = ""
        for index in range(17):
            inner = f"Layer{index + 1}" if index < 16 else "Ticket"
            layers += f"struct Layer{index} {{ inner: {inner} }}\n"
        value = "Ticket { n: 17 }"
        for index in range(16, -1, -1):
            value = f"Layer{index} {{ inner: {value} }}"
        self.assert_output(f"""
{layers}
fn main() {{
    let root = {value}
    drop(move root)
    println("done")
}}
""", ["drop:17", "done"])

    def test_explicit_drop_of_field_preserves_sibling_cleanup(self) -> None:
        self.assert_output("""
fn main() {
    let p = Pair { first: Ticket { n: 1 }, second: Ticket { n: 2 } }
    drop(p.first)
    println("after_field")
}
""", ["drop:1", "after_field", "drop:2"])

    def test_non_move_locals_clear_drop_flags_for_drop_in_place_and_forget(self) -> None:
        self.assert_output("""
fn cond_dip(flag: bool, id: i64) {
    let t = Ticket { n: id }
    if flag {
        builtin.drop_in_place[Ticket](t)
        println(f"dip_if:{id}")
    }
    println(f"dip_end:{id}")
}

fn cond_forget(flag: bool, id: i64) {
    let t = Ticket { n: id }
    if flag {
        builtin.forget(t)
    }
    println(f"fgt_end:{id}")
}

fn main() {
    let a = Ticket { n: 1 }
    drop(a)
    println("after_drop")

    let b = Ticket { n: 2 }
    builtin.drop_in_place[Ticket](b)
    println("after_dip")

    let p = Pair { first: Ticket { n: 3 }, second: Ticket { n: 4 } }
    builtin.drop_in_place[Pair](p)
    println("after_pair")

    let c = Ticket { n: 5 }
    builtin.forget(c)
    println("after_forget")

    cond_dip(true, 6)
    cond_dip(false, 7)
    cond_forget(true, 8)
    cond_forget(false, 9)

    let mut raw = Ticket { n: 10 }
    unsafe {
        let ptr: *mut Ticket = (&raw) as *mut Ticket
        builtin.drop_in_place[Ticket](ptr)
    }
    builtin.forget(raw)
    println("after_ptr")
}
""", [
            "drop:1",
            "after_drop",
            "drop:2",
            "after_dip",
            "drop:4",
            "drop:3",
            "after_pair",
            "after_forget",
            "drop:6",
            "dip_if:6",
            "dip_end:6",
            "dip_end:7",
            "drop:7",
            "fgt_end:8",
            "fgt_end:9",
            "drop:9",
            "drop:10",
            "after_ptr",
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

    def test_builtin_unreachable_short_circuits_subexpressions_and_preserves_lazy_ops(self) -> None:
        source = self.source("unreachable_expr.kova", self.RESOURCE + """
fn side_effect() -> i64 {
    println("side")
    return 11
}

fn dead_marker() -> i64 {
    println("dead")
    return 99
}

fn callee(a: i64, b: i64, c: i64) -> i64 {
    return a + b + c
}

fn neg_unreach(flag: bool) -> i64 {
    if flag { return 1 }
    return -builtin.unreachable[i64]()
}

fn cast_unreach(flag: bool) -> u64 {
    if flag { return 2 }
    return builtin.lossy_to[u64](builtin.unreachable[i64]())
}

fn call_unreach(flag: bool) -> i64 {
    if flag { return 3 }
    return callee(side_effect(), builtin.unreachable[i64](), dead_marker())
}

fn println_unreach(flag: bool) {
    if flag { return }
    println(builtin.unreachable[i64]())
}

fn drop_unreach(flag: bool) {
    if flag { return }
    drop(builtin.unreachable[Ticket]())
}

fn hint_unreach(flag: bool) -> i64 {
    if flag { return 4 }
    @unlikely builtin.unreachable()
    let _ = dead_marker()
    return 77
}

fn block_unreach(flag: bool) -> i64 {
    if flag { return 5 }
    return ({ let _ = side_effect(); builtin.unreachable[i64]() }) + dead_marker()
}

fn lazy_and() -> bool {
    return false && builtin.unreachable[bool]()
}

fn lazy_or() -> bool {
    return true || builtin.unreachable[bool]()
}

fn lazy_orelse() -> i64 {
    let x: Option[i64] = Some(42)
    return x ?? builtin.unreachable[i64]()
}

fn lazy_if() -> i64 {
    return if true { 7 } else { builtin.unreachable[i64]() }
}

fn main() {
    println(f"{neg_unreach(true)}")
    println(f"{cast_unreach(true)}")
    println(f"{call_unreach(true)}")
    println_unreach(true)
    drop_unreach(true)
    println(f"{hint_unreach(true)}")
    println(f"{block_unreach(true)}")
    println(f"{lazy_and()}")
    println(f"{lazy_or()}")
    println(f"{lazy_orelse()}")
    println(f"{lazy_if()}")
}
""")
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["1", "2", "3", "4", "5", "false", "true", "42", "7"])

        ir = self.emit_llvm(source, level=0)
        for fn_name in [
            "neg_unreach",
            "cast_unreach",
            "call_unreach",
            "println_unreach",
            "drop_unreach",
            "hint_unreach",
            "block_unreach",
        ]:
            m = re.search(rf"define\b[^\n]*{fn_name}[^\n]*\{{(?P<body>.*?)\n\}}", ir, re.DOTALL)
            self.assertIsNotNone(m, f"missing {fn_name} in IR")
            body = m.group("body")
            self.assertIn("unreachable", body, f"{fn_name} missing unreachable")
            self.assertNotIn("dead_marker", body, f"{fn_name} kept dead_marker")

        call_m = re.search(r"define\b[^\n]*call_unreach[^\n]*\{(?P<body>.*?)\n\}", ir, re.DOTALL)
        self.assertIsNotNone(call_m, ir)
        self.assertEqual(len(re.findall(r"call\b[^\n]*side_effect", call_m.group("body"))), 1, call_m.group("body"))
