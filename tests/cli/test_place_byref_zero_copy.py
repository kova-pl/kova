"""Run with pytest and KOVA_BIN, or pass the compiler as the first argument."""

import re
import sys
import tempfile
from pathlib import Path

from test_diag_agent_format import Compiler


BIG = """struct BigStruct { data: [8]i64 }
fn helper(s: BigStruct) -> i64 { return s.data[0] }
"""


def run_and_ir(kova, program):
    source = kova.source("main.kova", BIG + program)
    kova.run("run", source, "--backend=llvm", "--verify-llvm", "--sanitize=mem")
    return kova.run("check", source, "--backend=llvm", "--emit-llvm", "--opt=0").stdout.decode()


def function(ir, name):
    match = re.search(rf"^define [^\n]*@keel_fn_{re.escape(name)}\(.*?^\}}", ir, re.M | re.S)
    assert match, name
    return match.group()


def test_indexed_places(kova):
    ir = run_and_ir(kova, """
struct Batch { cols: [2]BigStruct }
impl BigStruct { fn method(self) -> i64 { return self.data[7] } }
fn scan(batch: Batch) -> i64 {
    let mut total: i64 = 0
    let mut n: i64 = 0
    while n < 100000 {
        let i = n % 2
        total += helper(batch.cols[i])
        total += batch.cols[i].method()
        n += 1
    }
    return total
}
fn main() -> i64 {
    let a = BigStruct { data: [1; 8] }
    let b = BigStruct { data: [2; 8] }
    let batch = Batch { cols: [a, b] }
    return if scan(batch) == 300000 { 0 } else { 1 }
}
""")
    loop = function(ir, "scan")
    for name in ("helper", "BigStruct.method"):
        body = function(ir, name)
        signature = body.splitlines()[0]
        for attr in ("ptr", "readonly", "nonnull", "noundef", "noalias", "captures(none)"):
            assert attr in signature, signature
        call = re.search(rf"call i64 @keel_fn_{re.escape(name)}\(ptr (%\w+)\)", loop)
        assert call, loop
        assert f"{call[1]} = getelementptr inbounds [2 x %struct.BigStruct]" in loop
        assert not re.search(r"(?:alloca|load|store) %struct\.(?:Batch|BigStruct)|memcpy|borrow.tmp|clone",
                             loop + body)


def test_indirect_and_vtable(kova):
    ir = run_and_ir(kova, """
trait Reader { @no_suspend fn read(self) -> i64 }
impl Reader for BigStruct { @no_suspend fn read(self) -> i64 { return self.data[7] } }
fn dispatch(reader: dyn Reader) -> i64 { return reader.read() }
fn main() -> i64 {
    let s = BigStruct { data: [21; 8] }
    let fp: fn(BigStruct) -> i64 = helper
    let first = fp(s)
    let reader: dyn Reader = s
    return if first + dispatch(reader) == 42 { 0 } else { 1 }
}
""")
    assert "@keel_fn_helper(%struct.BigStruct " in function(ir, "helper")
    assert "@keel_fn_BigStruct.read(%struct.BigStruct " in function(ir, "BigStruct.read")
    assert re.search(r"call i64 %\w+\(%struct.BigStruct ", ir)
    assert re.search(r"call i64 %", function(ir, "dispatch"))


def test_rvalue_and_small_parameters(kova):
    ir = run_and_ir(kova, """
@unique
struct Handle { n: i64 }
struct Pair { a: i64, b: i64 }
fn inspect(h: Handle) -> i64 { return h.n }
fn small(p: Pair) -> i64 { return p.a }
fn take(move s: BigStruct) -> i64 { return s.data[1] }
fn main() -> i64 {
    let h = Handle { n: 10 }
    let p = Pair { a: 10, b: 0 }
    let s = BigStruct { data: [11; 8] }
    let n = helper(BigStruct { data: [11; 8] })
    return if n + inspect(h) + small(p) + take(move s) == 42 { 0 } else { 1 }
}
""")
    assert "borrow.tmp" in function(ir, "main")
    assert "@keel_fn_inspect(ptr " in function(ir, "inspect")
    assert "@keel_fn_small(%struct.Pair " in function(ir, "small")
    assert "@keel_fn_take(%struct.BigStruct " in function(ir, "take")


if __name__ == "__main__":
    for test in (test_indexed_places, test_indirect_and_vtable, test_rvalue_and_small_parameters):
        with tempfile.TemporaryDirectory() as directory:
            test(Compiler(Path(sys.argv[1]).resolve(strict=True), Path(directory)))
