"""Run with pytest and KOVA_BIN, or pass the compiler as the first argument."""

import re
import sys
import tempfile
from pathlib import Path

from test_diag_agent_format import Compiler


BIG = """struct BigStruct { data: [8]i64 }
fn helper(s: BigStruct) -> i64 { return s.data[0] }
"""


def run_and_ir(kova, program, opts=(0,)):
    source = kova.source("main.kova", BIG + program)
    for opt in opts:
        args = ["run", source, "--backend=llvm", "--verify-llvm", f"--opt={opt}"]
        if opt == 0:
            args.append("--sanitize=mem")
        kova.run(*args)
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
        for attr in ("ptr", "readonly", "nonnull", "noundef"):
            assert attr in signature, signature
        for forbidden in ("noalias", "captures(none)"):
            assert forbidden not in signature, signature
        call = re.search(rf"call i64 @keel_fn_{re.escape(name)}\(ptr (%\w+)\)", loop)
        assert call, loop
        assert f"{call[1]} = getelementptr inbounds [2 x %struct.BigStruct]" in loop
        assert not re.search(r"(?:alloca|load|store) %struct\.(?:Batch|BigStruct)|memcpy|borrow.tmp|clone",
                             loop + body)


def test_normal_struct_field_zero_copy(kova):
    ir = run_and_ir(kova, """
struct Holder { pad: u8, big: BigStruct }
fn read_field(h: Holder) -> i64 {
    return helper(h.big)
}
fn main() -> i64 {
    let h = Holder { pad: 7, big: BigStruct { data: [42; 8] } }
    return if read_field(h) == 42 { 0 } else { 1 }
}
""", opts=(0, 2))
    caller = function(ir, "read_field")
    callee = function(ir, "helper")
    call = re.search(r"call i64 @keel_fn_helper\(ptr (%\w+)\)", caller)
    assert call, caller
    assert f"{call[1]} = getelementptr inbounds %struct.Holder" in caller
    assert not re.search(r"(?:alloca|load|store) %struct\.(?:Holder|BigStruct)|memcpy|borrow.tmp|clone",
                         caller + callee)


def test_packed_place_alignment_fallback(kova):
    ir = run_and_ir(kova, """
@repr(.packed)
struct PackedHolder { pad: u8, cols: [2]BigStruct, big: BigStruct }
struct Inner { big: BigStruct }
@repr(.packed)
struct PackedOuter { pad: u8, inner: Inner }
@inline(never)
fn read_packed_elem(h: PackedHolder) -> i64 {
    return helper(h.cols[0]) + helper(h.cols[1])
}
@inline(never)
fn read_packed_field(h: PackedHolder) -> i64 {
    return helper(h.big)
}
@inline(never)
fn read_nested_packed_field(o: PackedOuter) -> i64 {
    return helper(o.inner.big)
}
impl BigStruct {
    @inline(never)
    fn get0(self) -> i64 { return self.data[0] }
}
@inline(never)
fn read_raw_ptr_method(p: *mut BigStruct) -> i64 {
    return unsafe { p.get0() }
}
fn main() -> i64 {
    let h = PackedHolder {
        pad: 1,
        cols: [BigStruct { data: [10; 8] }, BigStruct { data: [12; 8] }],
        big: BigStruct { data: [15; 8] },
    }
    let o = PackedOuter { pad: 2, inner: Inner { big: BigStruct { data: [5; 8] } } }
    let mut xs: [1]BigStruct = [BigStruct { data: [7; 8] }]
    let total = read_packed_elem(h) + read_packed_field(h) + read_nested_packed_field(o) + read_raw_ptr_method(xs[..].as_mut_ptr())
    return if total == 49 { 0 } else { 1 }
}
""", opts=(0, 2))
    for fn_name in ("read_packed_elem", "read_packed_field", "read_nested_packed_field", "read_raw_ptr_method"):
        body = function(ir, fn_name)
        assert "borrow.tmp" in body, body
        assert "load %struct.BigStruct, ptr " in body and ", align 1" in body, body


def test_byref_returned_slice_not_nocapture(kova):
    ir = run_and_ir(kova, """
@inline(never)
fn view(b: BigStruct) -> []i64 {
    return b.data[0..4]
}
fn main() -> i64 {
    let mut b = BigStruct { data: [42; 8] }
    let s = view(b)
    b.data[0] = 99
    return if s[0] == 99 { 0 } else { 1 }
}
""", opts=(0, 2))
    sig = function(ir, "view").splitlines()[0]
    assert "ptr" in sig and "readonly" in sig, sig
    assert "captures(none)" not in sig, sig


def test_byref_aliased_mutation_not_noalias(kova):
    ir = run_and_ir(kova, """
@thread_local
let mut G: BigStruct = BigStruct { data: [1; 8] }
@inline(never)
fn clobber() {
    G.data[0] = 99
}
@inline(never)
fn read_across(x: BigStruct) -> i64 {
    let before = x.data[0]
    clobber()
    let after = x.data[0]
    return before * 1000 + after
}
@inline(never)
fn read_and_write_ptr(x: BigStruct, p: *mut BigStruct) -> i64 {
    let before = x.data[0]
    unsafe { (*p).data[0] = 99 }
    let after = x.data[0]
    return before * 1000 + after
}
fn main() -> i64 {
    G = BigStruct { data: [1; 8] }
    let r1 = read_across(G)
    let mut xs: [1]BigStruct = [BigStruct { data: [1; 8] }]
    let p = xs[..].as_mut_ptr()
    let r2 = read_and_write_ptr(xs[0], p)
    return if r1 == 1099 && r2 == 1099 { 0 } else { 1 }
}
""", opts=(0, 2))
    for name in ("read_across", "read_and_write_ptr"):
        sig = function(ir, name).splitlines()[0]
        assert "ptr" in sig and "readonly" in sig, sig
        assert "noalias" not in sig, sig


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
    for test in (
        test_indexed_places,
        test_normal_struct_field_zero_copy,
        test_packed_place_alignment_fallback,
        test_byref_returned_slice_not_nocapture,
        test_byref_aliased_mutation_not_noalias,
        test_indirect_and_vtable,
        test_rvalue_and_small_parameters,
    ):
        with tempfile.TemporaryDirectory() as directory:
            test(Compiler(Path(sys.argv[1]).resolve(strict=True), Path(directory)))
