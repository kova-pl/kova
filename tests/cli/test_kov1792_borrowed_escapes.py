"""Regression tests for KOV-1792: borrowed non-Copy ownership escapes."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class BorrowedNonCopyEscapeTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kova-kov1792-"))
        executable = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(executable, Path(directory))

    def _assert_rejected(self, filename: str, code_src: str, expected_code: str, expected_substr: str):
        source = self.kova.source(filename, code_src)
        diags = self.kova.diagnostics(source)
        self.assertTrue(
            any(d["code"] == expected_code and expected_substr in d["message"] for d in diags),
            f"expected {expected_code} containing {expected_substr!r}, got: {diags}",
        )

    def test_non_move_param_into_returned_struct_rejected(self):
        self._assert_rejected(
            "non_move_param_struct.kova",
            """
import std.collections

struct Out { v: Vec[i64] }

fn bad(v: Vec[i64]) -> Out {
    return Out { v: v }
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_non_move_param_into_vec_push_rejected(self):
        self._assert_rejected(
            "non_move_param_push.kova",
            """
import std.collections

fn bad(mut out: Vec[Vec[i64]], v: Vec[i64]) {
    out.push(v)
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_non_move_param_direct_return_rejected(self):
        self._assert_rejected(
            "non_move_param_return.kova",
            """
import std.collections

fn bad(v: Vec[i64]) -> Vec[i64] {
    return v
}
""",
            "E0713",
            "borrowed non-Copy parameter",
        )

    def test_mut_self_escape_direct_and_via_local_rejected(self):
        cases = (
            ("mut_self_direct.kova", "return self"),
            ("mut_self_local.kova", "let mut out = self\n        return out"),
        )
        for filename, body in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    f"""
import std.collections

struct S {{
    buf: Vec[i64],
}}

impl S {{
    fn bad(mut self) -> S {{
        {body}
    }}
}}
""",
                    "E0713",
                    "mut self",
                )

    def test_indexed_non_copy_element_binding_rejected(self):
        cases = (
            (
                "index_vec_holder.kova",
                """
import std.collections

struct Holder { buf: Vec[i64] }

fn bad(blocks: Vec[Holder], idx: i64) -> i64 {
    let slot = blocks[idx]
    return slot.buf.len()
}
""",
            ),
            (
                "index_slice_non_copy.kova",
                """
@unique
struct SyncAtomicU64 { val: u64 }

fn bad(slots: []SyncAtomicU64, idx: i64) -> u64 {
    let slot = slots[idx]
    return slot.val
}
""",
            ),
        )
        for filename, src in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    src,
                    "E0713",
                    "indexed container",
                )

    def test_indexed_vec_as_slice_return_escape_rejected(self):
        cases = (
            ("slice_return_direct.kova", "return samples[idx].as_slice()"),
            ("slice_return_local.kova", "let s = samples[idx].as_slice()\n    return s"),
        )
        for filename, ret_stmt in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    f"""
import std.collections

fn bad(idx: i64) -> []i64 {{
    let mut samples = Vec[Vec[i64]].new()
    let mut row = Vec[i64].new()
    row.push(42)
    samples.push(move row)
    {ret_stmt}
}}
""",
                    "E0712",
                    "cannot return a borrowed slice",
                )

    def test_owned_parameter_slice_escape_rejected(self):
        for body in ("return v.as_slice()", "let s = v.as_slice()\n    return s"):
            with self.subTest(body=body):
                self._assert_rejected(
                    "owned_slice.kova",
                    f"""
import std.collections
fn bad(move v: Vec[i64]) -> []i64 {{
    {body}
}}
""",
                    "E0712",
                    "cannot return a borrowed slice",
                )

    def test_borrowed_parameter_slice_return_allowed(self):
        source = self.kova.source(
            "borrowed_slice.kova",
            """
import std.collections
fn view(v: Vec[i64]) -> []i64 { return v.as_slice() }
fn view_mut(mut v: Vec[i64]) -> []i64 {
    let s = v.as_slice()
    return s
}
fn main() -> i64 {
    let mut v = Vec[i64].new()
    v.push(42)
    assert(view(v)[0] == 42)
    assert(view_mut(mut v)[0] == 42)
    return 0
}
""",
        )
        self.kova.run("check", source)
        self.kova.run("run", "--sanitize=mem", source)

    def test_explicit_move_and_borrowed_inplace_uses_pass_and_run_cleanly(self):
        source = self.kova.source(
            "kov1792_valid.kova",
            """
import std.collections

struct Out { v: Vec[i64] }

struct Holder { buf: Vec[i64] }

impl Holder {
    fn into_self(move self) -> Holder {
        return self
    }

    fn mutate_and_return(move mut self, x: i64) -> Holder {
        self.buf.push(x)
        return self
    }

    fn view(self) -> []i64 {
        return self.buf.as_slice()
    }
}

fn wrap_owned(move v: Vec[i64]) -> Out {
    return Out { v: move v }
}

fn push_owned(mut out: Vec[Vec[i64]], move v: Vec[i64]) {
    out.push(move v)
}

fn sum_indexed_slice(idx: i64) -> i64 {
    let mut samples = Vec[Vec[i64]].new()
    let mut row = Vec[i64].new()
    row.push(10)
    row.push(32)
    samples.push(move row)
    let view = samples[idx].as_slice()
    return view[0] + view[1]
}

fn main() -> i64 {
    let mut v1 = Vec[i64].new()
    v1.push(7)
    let wrapped = wrap_owned(move v1)
    assert(wrapped.v.len() == 1)

    let mut nested = Vec[Vec[i64]].new()
    let mut v2 = Vec[i64].new()
    v2.push(9)
    push_owned(mut nested, move v2)
    assert(nested.len() == 1)

    let mut hbuf = Vec[i64].new()
    hbuf.push(1)
    let h = Holder { buf: move hbuf }
    let mut h2 = h.into_self()
    let h3 = h2.mutate_and_return(2)
    assert(h3.view().len() == 2)

    let mut blocks = Vec[Holder].new()
    blocks.push(move h3)
    assert(blocks[0].buf.len() == 2)
    assert(blocks[0].view()[1] == 2)

    assert(sum_indexed_slice(0) == 42)
    return 0
}
""",
        )
        self.kova.run("check", source)
        self.kova.run("run", "--sanitize=mem", source)


    def test_pattern1_struct_owning_vec_and_composites_rejected(self):
        cases = (
            (
                "holder_into_struct.kova",
                """
import std.collections.{Vec}
struct Holder { buf: Vec[i64] }
struct Out { h: Holder }
fn bad(h: Holder) -> Out { return Out { h: h } }
""",
                "borrowed non-Copy parameter",
            ),
            (
                "holder_into_push.kova",
                """
import std.collections.{Vec}
struct Holder { buf: Vec[i64] }
fn bad(mut out: Vec[Holder], h: Holder) { out.push(h) }
""",
                "borrowed non-Copy parameter",
            ),
            (
                "vec_into_local.kova",
                """
import std.collections.{Vec}
fn bad(v: Vec[i64]) -> i64 {
    let x = v
    return x.len()
}
""",
                "borrowed non-Copy parameter",
            ),
            (
                "vec_into_array.kova",
                """
import std.collections.{Vec}
fn bad(v: Vec[i64]) -> i64 {
    let a: [1]Vec[i64] = [v]
    return a[0].len()
}
""",
                "borrowed non-Copy parameter",
            ),
            (
                "vec_into_tuple.kova",
                """
import std.collections.{Vec}
fn bad(v: Vec[i64]) -> (Vec[i64], i64) { return (v, 1) }
""",
                "borrowed non-Copy parameter",
            ),
            (
                "vec_into_some.kova",
                """
import std.collections.{Vec}
fn bad(v: Vec[i64]) -> Option[Vec[i64]] { return Some(v) }
""",
                "borrowed non-Copy parameter",
            ),
        )
        for filename, src, substr in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(filename, src, "E0713", substr)

    def test_pattern2_self_and_mut_self_tail_escapes_rejected(self):
        cases = (
            ("mut_self_tail.kova", "mut self", "self", "mut self"),
            ("imm_self_return.kova", "self", "return self", "borrowed `self`"),
            ("mut_self_struct.kova", "mut self", "let x = self\n        return x", "mut self"),
        )
        for filename, recv, body, substr in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(
                    filename,
                    f"""
import std.collections.{{Vec}}
struct S {{ buf: Vec[i64] }}
impl S {{
    fn bad({recv}) -> S {{
        {body}
    }}
}}
""",
                    "E0713",
                    substr,
                )

    def test_pattern3_forwarding_non_move_mut_param_to_move_callee_rejected(self):
        cases = (
            (
                "fwd_mut_to_move_mut_via_mut.kova",
                """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn bad(mut v: Vec[i64]) -> i64 {
    let out = id_move_mut(mut v)
    return out.len()
}
""",
                "E0203",
                "does not accept `mut`",
            ),
            (
                "fwd_mut_to_move_mut_via_move.kova",
                """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn bad(mut v: Vec[i64]) -> i64 {
    let out = id_move_mut(move v)
    return out.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "fwd_mut_to_move_mut_bare.kova",
                """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn bad(mut v: Vec[i64]) -> i64 {
    let out = id_move_mut(v)
    return out.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "fwd_mut_to_move_via_move.kova",
                """
import std.collections.{Vec}
fn id_move(move v: Vec[i64]) -> Vec[i64] { return v }
fn bad(mut v: Vec[i64]) -> i64 {
    let out = id_move(move v)
    return out.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "fwd_mut_to_generic_move_via_move.kova",
                """
import std.collections.{Vec}
fn id_gen[T](move x: T) -> T { return x }
fn bad(mut v: Vec[i64]) -> i64 {
    let out = id_gen(move v)
    return out.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "fwd_mut_to_trait_move_via_move.kova",
                """
import std.collections.{Vec}
trait Sink { fn take(self, move v: Vec[i64]) -> Vec[i64] }
struct S {}
impl Sink for S { fn take(self, move v: Vec[i64]) -> Vec[i64] { return v } }
fn bad(s: S, mut v: Vec[i64]) -> i64 {
    let out = s.take(move v)
    return out.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "fwd_mut_to_move_self_method.kova",
                """
import std.collections.{Vec}
struct S { buf: Vec[i64] }
impl S { fn into_mut(move mut self) -> S { self.buf.push(1); return self } }
fn bad(mut s: S) -> i64 {
    let out = s.into_mut()
    return out.buf.len()
}
""",
                "E0713",
                "borrowed non-Copy parameter",
            ),
            (
                "local_mut_to_move_mut_use_after_move.kova",
                """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(10)
    let out = id_move_mut(move v)
    return v.len() + out.len()
}
""",
                "E0208",
                "use of moved `@unique` value",
            ),
            (
                "closure_mut_to_move_mut_is_once_fn.kova",
                """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(10)
    let mut f = move || -> Vec[i64] { return id_move_mut(move v) }
    let a = f()
    let b = f()
    return a.len() + b.len()
}
""",
                "E0941",
                "once fn",
            ),
        )
        for filename, src, code, substr in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(filename, src, code, substr)

        ok_once = self.kova.source(
            "closure_mut_to_move_mut_once_ok.kova",
            """
import std.collections.{Vec}
fn id_move_mut(move mut v: Vec[i64]) -> Vec[i64] { v.push(1); return v }
fn main() -> i64 {
    let mut v = Vec[i64].new()
    v.push(10)
    let f = move || -> Vec[i64] { return id_move_mut(move v) }
    let out = f()
    assert(out.len() == 2)
    return 0
}
""",
        )
        self.kova.run("check", ok_once)
        self.kova.run("run", "--sanitize=mem", ok_once)

    def test_pattern4_indexed_drop_types_and_fields_rejected(self):
        cases = (
            (
                "index_std_sync_atomic.kova",
                """
import std.sync.atomic.{SyncAtomicU64, Ordering}
fn bad(slots: []SyncAtomicU64, idx: i64) -> u64 {
    let slot = slots[idx]
    return slot.load(.Relaxed)
}
""",
            ),
            (
                "index_slice_vec_u8.kova",
                """
import std.collections.{Vec}
fn bad(rows: []Vec[u8], idx: i64) -> i64 {
    let row = rows[idx]
    return row.len()
}
""",
            ),
            (
                "index_fixed_array_holder.kova",
                """
import std.collections.{Vec}
struct Holder { buf: Vec[i64] }
fn bad(blocks: [2]Holder, idx: i64) -> i64 {
    let slot = blocks[idx]
    return slot.buf.len()
}
""",
            ),
            (
                "index_field_move.kova",
                """
import std.collections.{Vec}
struct Holder { buf: Vec[i64] }
fn bad(blocks: Vec[Holder], idx: i64) -> Vec[i64] {
    return blocks[idx].buf
}
""",
            ),
            (
                "index_push_move.kova",
                """
import std.collections.{Vec}
fn bad(mut out: Vec[Vec[u8]], rows: []Vec[u8], idx: i64) {
    out.push(rows[idx])
}
""",
            ),
            (
                "index_drop_only_struct.kova",
                """
struct DropOnly { id: i64, drops: *mut i64 }
impl Drop for DropOnly {
    fn drop(move self) -> void { unsafe { *self.drops = *self.drops + 1 } }
}
fn bad(items: []DropOnly, idx: i64) -> i64 {
    let x = items[idx]
    return x.id
}
""",
            ),
        )
        for filename, src in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(filename, src, "E0713", "indexed container")

    def test_pattern5_array_repeat_non_copy_rejected_and_none_allowed(self):
        rejected = (
            (
                "repeat_local_vec.kova",
                """
import std.collections.{Vec}
fn bad() -> i64 {
    let v = Vec[i64].new()
    let a: [2]Vec[i64] = [v; 2]
    return a[0].len()
}
""",
                "cannot repeat non-Copy value in array literal",
            ),
            (
                "repeat_rvalue_vec.kova",
                """
import std.collections.{Vec}
fn bad() -> i64 {
    let a: [2]Vec[i64] = [Vec[i64].new(); 2]
    return a[0].len()
}
""",
                "cannot repeat non-Copy value in array literal",
            ),
            (
                "repeat_borrowed_len1.kova",
                """
import std.collections.{Vec}
fn bad(v: Vec[i64]) -> i64 {
    let a: [1]Vec[i64] = [v; 1]
    return a[0].len()
}
""",
                "borrowed non-Copy parameter",
            ),
            (
                "repeat_payload_enum_ctor.kova",
                """
import std.collections.{Vec}
enum E { Full(Vec[i64]), Empty }
fn bad() -> i64 {
    let a: [2]E = [E.Full(Vec[i64].new()); 2]
    match a[0] { E.Full(v) => v.len(), E.Empty => 0 }
}
""",
                "cannot repeat non-Copy value in array literal",
            ),
            (
                "repeat_some_vec_ctor.kova",
                """
import std.collections.{Vec}
fn bad() -> i64 {
    let a: [2]Option[Vec[i64]] = [Some(Vec[i64].new()); 2]
    match a[0] { Some(v) => v.len(), None => 0 }
}
""",
                "cannot repeat non-Copy value in array literal",
            ),
        )
        for filename, src, substr in rejected:
            with self.subTest(filename=filename):
                self._assert_rejected(filename, src, "E0713", substr)

        ok_none = self.kova.source(
            "repeat_unit_enum_ctors.kova",
            """
import std.collections.{Vec}
enum E { Full(Vec[i64]), Empty }
fn main() -> i64 {
    let a: [4]Option[Vec[i64]] = [None; 4]
    let b: [2]E = [E.Empty; 2]
    let c: [2]E = [.Empty; 2]
    assert(a[0].is_none())
    match b[0] { E.Full(_) => assert(false), E.Empty => assert(true) }
    match c[1] { E.Full(_) => assert(false), E.Empty => assert(true) }
    return 0
}
""",
        )
        self.kova.run("check", ok_none)
        self.kova.run("run", "--sanitize=mem", ok_none)

    def test_kov1791_borrowed_self_field_match_moves_rejected(self):
        cases = (
            (
                "steal_self_flag_local.kova",
                """
import std.collections.{Vec}
struct Holder { flags: Option[Vec[bool]] }
impl Holder {
    fn bad(self) -> i64 {
        match self.flags {
            Some(xs) => {
                let stolen = xs
                return stolen.len()
            }
            None => return 0,
        }
    }
}
""",
            ),
            (
                "move_self_flag_scrutinee.kova",
                """
import std.collections.{Vec}
struct Holder { flags: Option[Vec[bool]] }
impl Holder {
    fn bad(self) -> i64 {
        match move self.flags {
            Some(xs) => xs.len(),
            None => 0,
        }
    }
}
""",
            ),
            (
                "move_self_flag_pattern.kova",
                """
import std.collections.{Vec}
struct Holder { flags: Option[Vec[bool]] }
impl Holder {
    fn bad(self) -> i64 {
        match self.flags {
            Some(move xs) => xs.len(),
            None => 0,
        }
    }
}
""",
            ),
        )
        for filename, src in cases:
            with self.subTest(filename=filename):
                self._assert_rejected(filename, src, "E0713", "borrowed")


if __name__ == "__main__":
    unittest.main()
