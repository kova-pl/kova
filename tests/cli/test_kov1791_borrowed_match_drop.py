# verify_cmd: "${KOVA_BIN:-./build/kova}" test tests/conformance/io_bufreader_overflow_test.kova && uv run --with pytest pytest -q tests/cli/test_kov1791_borrowed_match_drop.py && python3 -B scripts/check_cpp_loc_guard.py
"""Regression tests for KOV-1791: borrowed match payload ownership and drop safety."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class BorrowedMatchDropTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1791-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def test_borrowed_match_payloads_do_not_double_free_or_underflow(self):
        source = self.kova.source("borrowed_match_safe.kova", """
import std.collections.{Vec}
import std.ffi.{out_i64}
import std.io.{println}
import std.mem.shared_handle.{SharedHandle}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

enum Wrap {
    A(SharedHandle[i64]),
    Empty,
}

enum TrackedWrap {
    One(DropCounter),
    Empty,
}

enum Pair {
    First(DropCounter),
    Second(DropCounter),
}

fn mixed(move pair: Pair) -> i64 {
    match pair {
        Pair.First(move c) => c.id,
        Pair.Second(_) => 0,
    }
}

fn guarded(move pair: Pair) -> i64 {
    match pair {
        Pair.First(move c) if c.id > 0 => c.id,
        _ => 0,
    }
}

fn conditional(move pair: Pair) -> i64 {
    if let Pair.First(move c) = pair {
        return c.id
    }
    return 0
}

enum Node {
    Lit(i64),
    Add(Vec[Node]),
}

impl Node {
    fn eval(self) -> i64 {
        match self {
            Node.Lit(v) => v,
            Node.Add(children) => {
                let mut total: i64 = 0
                let mut i: i64 = 0
                while i < children.len() {
                    total = total + children[i].eval()
                    i = i + 1
                }
                total
            }
        }
    }
}

fn inspect_wrap(w: Wrap) -> i64 {
    match w {
        Wrap.A(h) => h.strong_count(),
        Wrap.Empty => 0,
    }
}

fn inspect_opt_vec(v: Option[Vec[bool]]) -> i64 {
    match v {
        Some(xs) => xs.len(),
        None => 0,
    }
}

fn borrow_tracked(tw: TrackedWrap) -> i64 {
    match tw {
        TrackedWrap.One(c) => c.id,
        TrackedWrap.Empty => 0,
    }
}

fn consume_tracked(move tw: TrackedWrap) -> i64 {
    match move tw {
        TrackedWrap.One(c) => c.id,
        TrackedWrap.Empty => 0,
    }
}

fn main() -> i64 {
    // 1. SharedHandle in borrowed enum param: strong_count stays 1 across repeated matches.
    let h = SharedHandle.new(42)
    let w = Wrap.A(move h)
    assert(inspect_wrap(w) == 1)
    assert(inspect_wrap(w) == 1)

    // 2. Option[Vec[bool]] in borrowed param: no double-free.
    let mut vb = Vec[bool].new()
    vb.push(true)
    vb.push(false)
    vb.push(true)
    let opt: Option[Vec[bool]] = Some(move vb)
    assert(inspect_opt_vec(opt) == 3)
    assert(inspect_opt_vec(opt) == 3)

    // 3. Recursive enum Node { Add(Vec[Node]) } on borrowed self: no double-free.
    let mut kids = Vec[Node].new()
    kids.push(Node.Lit(10))
    kids.push(Node.Lit(32))
    let root = Node.Add(move kids)
    assert(root.eval() == 42)
    assert(root.eval() == 42)

    // 4. Explicit move drops exactly once; borrowed match drops zero times.
    let mut drops = out_i64()
    let dptr = drops.as_mut_ptr()
    {
        let tw = TrackedWrap.One(DropCounter { id: 7, drops: dptr })
        assert(borrow_tracked(tw) == 7)
        assert(unsafe { *dptr } == 0)
        assert(borrow_tracked(tw) == 7)
        assert(unsafe { *dptr } == 0)
        assert(consume_tracked(move tw) == 7)
        assert(unsafe { *dptr } == 1)
    }
    assert(unsafe { *dptr } == 1)

    // 5. Explicit move on local Option[DropCounter] drops exactly once.
    let mut drops2 = out_i64()
    let dptr2 = drops2.as_mut_ptr()
    {
        let opt_dc: Option[DropCounter] = Some(DropCounter { id: 9, drops: dptr2 })
        let got = match move opt_dc {
            Some(c) => c.id,
            None => 0,
        }
        assert(got == 9)
        assert(unsafe { *dptr2 } == 1)
    }
    assert(unsafe { *dptr2 } == 1)

    // 6. Borrowed if-let on Option[Vec[bool]] does not double-free.
    let mut vb2 = Vec[bool].new()
    vb2.push(true)
    let opt2: Option[Vec[bool]] = Some(move vb2)
    if let Some(xs) = opt2 {
        assert(xs.len() == 1)
    }
    if let Some(xs) = opt2 {
        assert(xs.len() == 1)
    }

    // 7. Only the matching move pattern takes over the scrutinee's drop.
    let mut drops3 = out_i64()
    let dptr3 = drops3.as_mut_ptr()
    assert(mixed(Pair.Second(DropCounter { id: 11, drops: dptr3 })) == 0)
    assert(unsafe { *dptr3 } == 1)
    assert(mixed(Pair.First(DropCounter { id: 12, drops: dptr3 })) == 12)
    assert(unsafe { *dptr3 } == 2)

    assert(guarded(Pair.First(DropCounter { id: -1, drops: dptr3 })) == 0)
    assert(unsafe { *dptr3 } == 3)
    assert(guarded(Pair.First(DropCounter { id: 13, drops: dptr3 })) == 13)
    assert(unsafe { *dptr3 } == 4)
    assert(conditional(Pair.Second(DropCounter { id: 14, drops: dptr3 })) == 0)
    assert(unsafe { *dptr3 } == 5)
    assert(conditional(Pair.First(DropCounter { id: 15, drops: dptr3 })) == 15)
    assert(unsafe { *dptr3 } == 6)

    println("KOV_1791_OK")
    return 0
}
""")
        result = self.kova.run("run", source, status=0)
        self.assertIn(b"KOV_1791_OK", result.stdout)

    def test_owning_binding_or_move_from_borrowed_scrutinee_rejected_with_e0713(self):
        cases = (
            ("return_from_nonmoving_sibling", """
import std.collections.{Vec}
enum Pair { First(Vec[bool]), Second(Vec[bool]) }
fn bad(move pair: Pair) -> Vec[bool] {
    return match pair {
        Pair.First(move xs) => xs,
        Pair.Second(ys) => ys,
    }
}
fn main() -> i64 { return 0 }
"""),
            ("return_from_local_match", """
import std.collections.{Vec}
fn bad() -> Vec[bool] {
    let v: Option[Vec[bool]] = Some(Vec[bool].new())
    return match v {
        Some(xs) => xs,
        None => Vec[bool].new(),
    }
}
fn main() -> i64 { return 0 }
"""),
            ("return_from_local_if_let", """
import std.collections.{Vec}
fn bad() -> Vec[bool] {
    let v: Option[Vec[bool]] = Some(Vec[bool].new())
    if let Some(xs) = v {
        return xs
    }
    return Vec[bool].new()
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_on_borrowed_wrap", """
import std.mem.shared_handle.{SharedHandle}
enum Wrap { A(SharedHandle[i64]), Empty }
fn bad(w: Wrap) -> i64 {
    match w {
        Wrap.A(move h) => h.strong_count(),
        Wrap.Empty => 0,
    }
}
fn main() -> i64 { return 0 }
"""),
            ("move_scrut_on_borrowed_wrap", """
import std.mem.shared_handle.{SharedHandle}
enum Wrap { A(SharedHandle[i64]), Empty }
fn bad(w: Wrap) -> i64 {
    match move w {
        Wrap.A(h) => h.strong_count(),
        Wrap.Empty => 0,
    }
}
fn main() -> i64 { return 0 }
"""),
            ("return_borrowed_match_bind_wrap", """
import std.mem.shared_handle.{SharedHandle}
enum Wrap { A(SharedHandle[i64]), Empty }
fn bad(w: Wrap) -> SharedHandle[i64] {
    match w {
        Wrap.A(h) => { return h }
        Wrap.Empty => { return SharedHandle.new(0) }
    }
}
fn main() -> i64 { return 0 }
"""),
            ("tail_borrowed_match_bind_wrap", """
import std.mem.shared_handle.{SharedHandle}
enum Wrap { A(SharedHandle[i64]), Empty }
fn bad(w: Wrap) -> SharedHandle[i64] {
    return match w {
        Wrap.A(h) => h,
        Wrap.Empty => SharedHandle.new(0),
    }
}
fn main() -> i64 { return 0 }
"""),
            ("move_from_nested_borrowed_result", """
import std.bytes.{Bytes}
fn bad(res: Result[Option[Bytes], i64]) -> i64 {
    match res {
        Ok(opt) => match opt {
            Some(move bytes) => bytes.len(),
            None => 0,
        },
        Err(_) => 0,
    }
}
fn main() -> i64 { return 0 }
"""),
            ("drop_borrowed_opt_vec", """
import std.collections.{Vec}
fn bad(v: Option[Vec[bool]]) -> void {
    match v {
        Some(xs) => { xs.drop() }
        None => {}
    }
}
fn main() -> i64 { return 0 }
"""),
            ("return_unique_field_from_borrowed_payload", """
import std.collections.{Vec}
@unique
struct Payload { items: Vec[bool] }
fn bad(v: Option[Payload]) -> Vec[bool] {
    match v {
        Some(payload) => { return payload.items }
        None => { return Vec[bool].new() }
    }
}
fn main() -> i64 { return 0 }
"""),
            ("return_borrowed_node_children", """
import std.collections.{Vec}
enum Node { Lit(i64), Add(Vec[Node]) }
impl Node {
    fn steal(self) -> Vec[Node] {
        match self {
            Node.Add(children) => { return children }
            Node.Lit(_) => { return Vec[Node].new() }
        }
    }
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_on_borrowed_if_let", """
import std.collections.{Vec}
fn bad(v: Option[Vec[bool]]) -> i64 {
    if let Some(move xs) = v {
        return xs.len()
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
        )
        for name, body in cases:
            with self.subTest(case=name):
                source = self.kova.source(f"{name}.kova", body)
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0713" for d in diags),
                    f"expected E0713 for {name}, got: {diags}",
                )


    def test_while_let_borrowed_move_and_owned_drop_safety(self):
        source = self.kova.source("while_let_drop_safety.kova", """
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn consume(move c: DropCounter) -> i64 {
    return c.id
}

fn next_owned(state: *mut i64, drops: *mut i64) -> Option[DropCounter] {
    unsafe {
        let cur = *state
        if cur >= 3 {
            return None
        }
        *state = cur + 1
        return Some(DropCounter { id: cur + 1, drops: drops })
    }
}

fn check_borrowed_while_let() -> i64 {
    let mut drops = out_i64()
    let dptr = drops.as_mut_ptr()
    let mut sum: i64 = 0
    {
        let opt_local = Some(DropCounter { id: 42, drops: dptr })
        while let Some(x) = opt_local {
            sum += x.id
            break
        }
    }
    assert_eq(sum, 42)
    return unsafe { *dptr }
}

fn check_move_while_let() -> i64 {
    let mut drops = out_i64()
    let dptr = drops.as_mut_ptr()
    let mut sum: i64 = 0
    {
        let opt_local = Some(DropCounter { id: 99, drops: dptr })
        while let Some(move x) = opt_local {
            sum += consume(move x)
            break
        }
    }
    assert_eq(sum, 99)
    return unsafe { *dptr }
}

fn check_owned_temp_while_let() -> i64 {
    let mut drops = out_i64()
    let dptr = drops.as_mut_ptr()
    let mut state = out_i64()
    let sptr = state.as_mut_ptr()
    let mut sum: i64 = 0
    while let Some(x) = next_owned(sptr, dptr) {
        sum += x.id
    }
    assert_eq(sum, 6)
    return unsafe { *dptr }
}

fn main() -> i64 {
    assert_eq(check_borrowed_while_let(), 1)
    assert_eq(check_move_while_let(), 1)
    assert_eq(check_owned_temp_while_let(), 3)
    println("while-let-drop-ok")
    return 0
}
""")
        result = self.kova.run("run", source, status=0)
        self.assertEqual(result.stdout.strip(), b"while-let-drop-ok")

    def test_while_let_borrow_forwarding_drop_safety(self):
        source = self.kova.source("while_let_borrow_forwarding.kova", """
import std.ffi.{out_i64}
import std.io.{println}

@unique
struct DropCounter {
    id: i64,
    drops: *mut i64,
}

impl Drop for DropCounter {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn sum_borrowed_orelse(opt: Option[Option[DropCounter]], fb: Option[DropCounter]) -> i64 {
    let mut sum: i64 = 0
    while let Some(x) = (opt orelse fb) {
        sum += x.id
        break
    }
    return sum
}

fn check_while_let_try_local(drops: *mut i64) -> Option[i64] {
    let opt: Option[Option[DropCounter]] = Some(Some(DropCounter { id: 33, drops: drops }))
    let mut sum: i64 = 0
    while let Some(x) = opt? {
        sum += x.id
        break
    }
    return Some(sum)
}

fn main() -> i64 {
    let mut d1 = out_i64()
    let p1 = d1.as_mut_ptr()
    let mut s1: i64 = 0
    {
        let opt: Option[Option[DropCounter]] = Some(Some(DropCounter { id: 11, drops: p1 }))
        let fb: Option[DropCounter] = None
        while let Some(x) = (opt orelse fb) {
            s1 += x.id
            break
        }
    }
    assert_eq(s1, 11)
    assert_eq(unsafe { *p1 }, 1)

    let mut d2 = out_i64()
    let p2 = d2.as_mut_ptr()
    let mut s2: i64 = 0
    {
        let opt: Option[Option[DropCounter]] = None
        let fb: Option[DropCounter] = Some(DropCounter { id: 22, drops: p2 })
        while let Some(x) = (opt orelse fb) {
            s2 += x.id
            break
        }
    }
    assert_eq(s2, 22)
    assert_eq(unsafe { *p2 }, 1)

    let mut d3 = out_i64()
    let p3 = d3.as_mut_ptr()
    {
        let opt: Option[Option[DropCounter]] = Some(Some(DropCounter { id: 44, drops: p3 }))
        let fb: Option[DropCounter] = None
        assert_eq(sum_borrowed_orelse(opt, fb), 44)
    }
    assert_eq(unsafe { *p3 }, 1)

    let mut d4 = out_i64()
    let p4 = d4.as_mut_ptr()
    match check_while_let_try_local(p4) {
        Some(v) => assert_eq(v, 33),
        None => assert(false),
    }
    assert_eq(unsafe { *p4 }, 1)

    let mut d5a = out_i64()
    let p5a = d5a.as_mut_ptr()
    let mut d5b = out_i64()
    let p5b = d5b.as_mut_ptr()
    let mut s5: i64 = 0
    {
        let cond = true
        let opt1: Option[DropCounter] = Some(DropCounter { id: 55, drops: p5a })
        let opt2: Option[DropCounter] = Some(DropCounter { id: 66, drops: p5b })
        while let Some(x) = match cond { true => opt1, false => opt2 } {
            s5 += x.id
            break
        }
    }
    assert_eq(s5, 55)
    assert_eq(unsafe { *p5a }, 1)
    assert_eq(unsafe { *p5b }, 1)

    println("while-let-forward-ok")
    return 0
}
""")
        result = self.kova.run("run", source, status=0)
        self.assertEqual(result.stdout.strip(), b"while-let-forward-ok")
        san = self.kova.run("run", "--sanitize=mem", source, status=0)
        self.assertEqual(san.stdout.strip(), b"while-let-forward-ok")

    def test_while_let_borrowed_payload_move_rejected_e0713(self):
        cases = (
            ("consume_borrowed_while_let_payload", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt_local: Option[DropCounter]) -> i64 {
    while let Some(x) = opt_local {
        let _ = consume(x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("consume_local_borrowed_while_let_payload", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let opt_local = Some(DropCounter { id: 1 })
    while let Some(x) = opt_local {
        let _ = consume(x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_on_borrowed_while_let_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt_param: Option[DropCounter]) -> i64 {
    while let Some(move x) = opt_param {
        let _ = consume(move x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("consume_orelse_while_let_borrowed_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt: Option[Option[DropCounter]], fb: Option[DropCounter]) -> i64 {
    while let Some(x) = (opt orelse fb) {
        let _ = consume(x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_orelse_while_let_borrowed_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt: Option[Option[DropCounter]], fb: Option[DropCounter]) -> i64 {
    while let Some(move x) = (opt orelse fb) {
        let _ = consume(move x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_orelse_while_let_local", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad() -> i64 {
    let opt: Option[Option[DropCounter]] = Some(Some(DropCounter { id: 1 }))
    let fb: Option[DropCounter] = None
    while let Some(move x) = (opt orelse fb) {
        let _ = consume(move x)
        break
    }
    return 0
}
fn main() -> i64 { return bad() }
"""),
            ("consume_try_while_let_borrowed_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(opt: Option[Option[DropCounter]]) -> Option[i64] {
    while let Some(x) = opt? {
        let _ = consume(x)
        break
    }
    return Some(0)
}
fn main() -> i64 { return 0 }
"""),
            ("consume_match_while_let_borrowed_param", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(cond: bool, opt1: Option[DropCounter], opt2: Option[DropCounter]) -> i64 {
    while let Some(x) = match cond { true => opt1, false => opt2 } {
        let _ = consume(x)
        break
    }
    return 0
}
fn main() -> i64 { return 0 }
"""),
            ("move_pat_match_while_let_local", """
@unique
struct DropCounter { id: i64 }
fn consume(move c: DropCounter) -> i64 { return c.id }
fn bad(cond: bool) -> i64 {
    let opt1: Option[DropCounter] = Some(DropCounter { id: 1 })
    let opt2: Option[DropCounter] = Some(DropCounter { id: 2 })
    while let Some(move x) = match cond { true => opt1, false => opt2 } {
        let _ = consume(move x)
        break
    }
    return 0
}
fn main() -> i64 { return bad(true) }
"""),
        )
        for name, body in cases:
            with self.subTest(case=name):
                source = self.kova.source(f"{name}.kova", body)
                diags = self.kova.diagnostics(source)
                self.assertTrue(
                    any(d["code"] == "E0713" for d in diags),
                    f"expected E0713 for {name}, got: {diags}",
                )


if __name__ == "__main__":
    unittest.main()
