"""Mega-PR 2B Live Compiler Tests: KOV-2004 (Single-Source & Aggregate Borrowed
Views, String.as_bytes SSO/Heap, R25 Copy Rules, R26 MVS Params) and KOV-2008
(Reusable-Buffer Cursor Callback Window & Row Invalidation).
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "mega-2b" / "kova.exe")).resolve()


class Kov2004And2008BorrowViewsCursorTests(unittest.TestCase):
    def setUp(self):
        self.kova = KOVA_BIN
        self.assertTrue(self.kova.is_file(), f"Missing Kova compiler binary: {self.kova}")
        self.env = {
            **os.environ,
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_NO_CACHE": "1",
            "KEEL_NO_CACHE": "1",
        }

    def run_kova(self, *args, cwd=ROOT, expected_rc=0, timeout=180):
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout, encoding="utf-8",
        )
        self.assertEqual(
            res.returncode,
            expected_rc,
            f"cmd={args}\nrc={res.returncode} (expected {expected_rc})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        return res

    def check_src(self, name: str, src: str, expected_rc: int = 0, diag_substr: str = ""):
        with tempfile.TemporaryDirectory(prefix="mega2b-2004-2008-") as td:
            p = Path(td) / name
            p.write_text(src, encoding="utf-8")
            res = self.run_kova("check", p, expected_rc=expected_rc)
            if diag_substr:
                self.assertIn(diag_substr, res.stdout + res.stderr)
            return res

    def run_src(self, name: str, src: str, expect_stdout: str = ""):
        with tempfile.TemporaryDirectory(prefix="mega2b-2004-2008-run-") as td:
            p = Path(td) / name
            p.write_text(src, encoding="utf-8")
            res = self.run_kova("run", "--opt=0", p, expected_rc=0)
            if expect_stdout:
                self.assertIn(expect_stdout, res.stdout)
            return res

    # ── KOV-2004: Single-source views, String.as_bytes, R25 & R26 ────────────

    def test_kov2004_positive_single_source_sso_heap_r25_r26_and_snapshot(self):
        src = """\
import std.bytes.{Bytes}
import std.collections.{Vec}

struct Buffer {
    buf: Vec[u8],
}

struct HeaderView {
    hdr: []u8,
    body: []u8,
}

impl Buffer {
    fn slice_range(self, start: i64, end: i64) -> []u8 {
        return self.buf.as_slice()[start..end]
    }

    fn split_header(self, split: i64) -> HeaderView {
        let all = self.buf.as_slice()
        return HeaderView { hdr: all[0..split], body: all[split..all.len()] }
    }
}

fn project_param_header(b: Buffer, split: i64) -> HeaderView {
    return b.split_header(split)
}

// RFC 0062 / R26: Forwarding an already-existing external View inside a Copy struct is legal.
struct Hybrid {
    arr: [4]i64,
    ext: []i64,
}

fn forward_external_view(h: Hybrid) -> []i64 {
    return h.ext[0..2]
}

fn consume_vec(move v: Vec[u8]) -> i64 {
    return v.len()
}

fn main() -> i64 {
    // 1. Single-source views from self, param, and aggregate view fields.
    let mut b = Buffer { buf: Vec[u8].new() }
    b.buf.push(10)
    b.buf.push(20)
    b.buf.push(30)
    b.buf.push(40)
    let r = b.slice_range(1, 3)
    assert_eq(builtin.to[i64](r[0]), 20)
    assert_eq(builtin.to[i64](r[1]), 30)

    let hv = project_param_header(b, 2)
    assert_eq(hv.hdr.len(), 2)
    assert_eq(hv.body.len(), 2)
    assert_eq(builtin.to[i64](hv.body[0]), 30)

    // 2. RFC 0062 / R25: Shared View copy shares provenance without copying payload.
    let v1 = b.slice_range(0, 4)
    let v2 = v1
    assert_eq(builtin.to[i64](v1[0]) + builtin.to[i64](v2[3]), 50)

    // 3. Explicit owned snapshot does NOT inherit borrow (survives owner move!).
    let mut src_vec = Vec[u8].new()
    src_vec.push(65)
    src_vec.push(66)
    let snap = Bytes.from_slice(src_vec.as_slice())
    defer snap.drop()
    let moved_len = consume_vec(move src_vec)
    assert_eq(moved_len, 2)
    assert_eq(builtin.to[i64](snap.as_slice()[0]), 65)

    // 4. String.as_bytes witness for BOTH inline SSO (<= 23B) and heap (>= 24B).
    let sso_22 = "short-sso-22-bytes-ok!"
    let sso_23 = "short-sso-23-bytes-ok!!"
    let heap_40 = "this-string-exceeds-23-bytes-heap-backed"
    assert_eq(sso_22.as_bytes().len(), 22)
    assert_eq(sso_23.as_bytes().len(), 23)
    assert_eq(heap_40.as_bytes().len(), 40)
    assert_eq(sso_22.bytes().len(), 22)
    assert_eq(heap_40.bytes().len(), 40)
    let sso_copy = sso_22.as_bytes()
    let sso_copy2 = sso_copy
    assert_eq(builtin.to[i64](sso_copy2[0]), 115)
    let heap_snap = Bytes.from_slice(heap_40.as_bytes())
    defer heap_snap.drop()
    assert_eq(heap_snap.len(), 40)

    // 5. R26 external View forwarding from Copy carrier struct.
    let backing: [3]i64 = [7, 8, 9]
    let hyb = Hybrid { arr: [1, 2, 3, 4], ext: backing[..] }
    let fwd = forward_external_view(hyb)
    assert_eq(fwd[0] + fwd[1], 15)

    println("KOV2004_POS_OK")
    return 0
}
"""
        self.run_src("kov2004_pos.kova", src, expect_stdout="KOV2004_POS_OK")

    def test_kov2004_negative_escapes_r25_and_r26(self):
        cases = (
            (
                "local_stack_escape.kova",
                "E0712",
                """\
fn bad() -> []i64 {
    let arr: [4]i64 = [1, 2, 3, 4]
    return arr[..]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "temp_sso_string_as_bytes_escape.kova",
                "E0712",
                """\
fn bad() -> []u8 {
    return "inline-sso".as_bytes()
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "temp_heap_string_as_bytes_escape.kova",
                "E0712",
                """\
fn bad() -> []u8 {
    return "heap-backed-string-longer-than-23-bytes".as_bytes()
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "string_sso_rebind_invalidates_view.kova",
                "E0712",
                """\
fn bad() -> u8 {
    let mut s = "short-sso"
    let v = s.as_bytes()
    s = "other-sso"
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "string_heap_rebind_invalidates_copied_view.kova",
                "E0712",
                """\
fn bad() -> u8 {
    let mut s = "heap-backed-string-longer-than-23-bytes"
    let v1 = s.as_bytes()
    let v2 = v1
    s = "replacement-heap-string-longer-than-23-bytes"
    return v2[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r25_shared_view_copy_post_owner_move.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn consume(move v: Vec[u8]) -> i64 { return v.len() }
fn bad() -> u8 {
    let mut v = Vec[u8].new()
    v.push(9)
    let v1 = v.as_slice()
    let v2 = v1
    let _ = consume(move v)
    return v2[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r25_shared_view_copy_post_owner_mutation.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Table { buf: Vec[u8] }
impl Table {
    fn slice_range(self, start: i64, end: i64) -> []u8 { return self.buf.as_slice()[start..end] }
    fn clear(mut self) { self.buf.clear() }
}
fn bad() -> u8 {
    let mut t = Table { buf: Vec[u8].new() }
    t.buf.push(1)
    let v1 = t.slice_range(0, 1)
    let v2 = v1
    t.clear()
    return v2[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r25_exclusive_mut_view_tuple_duplicate.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let s: []mut i64 = v.as_mut_slice()
    let p = (s, s)
    p.0[0] = 1
    p.1[0] = 2
    return p.0[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r25_exclusive_mut_view_array_repeat.kova",
                "E0713",
                """\
import std.collections.{Vec}
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let s: []mut i64 = v.as_mut_slice()
    let a: [2][]mut i64 = [s; 2]
    a[0][0] = 1
    return a[1][0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r25_exclusive_mut_view_struct_duplicate.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Pair { a: []mut i64, b: []mut i64 }
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let s: []mut i64 = v.as_mut_slice()
    let p = Pair { a: s, b: s }
    p.a[0] = 1
    p.b[0] = 2
    return p.a[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r26_large_copy_struct_inline_array_escape.kova",
                "E0712",
                """\
struct BigCopy { arr: [8]i64 }
fn bad(p: BigCopy) -> []i64 { return p.arr[..] }
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r26_copy_array_param_escape.kova",
                "E0712",
                """\
fn bad(arr: [8]i64) -> []i64 { return arr[..] }
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r26_hybrid_struct_escape_inline_array.kova",
                "E0712",
                """\
struct Hybrid { arr: [4]i64, ext: []i64 }
fn bad(h: Hybrid) -> []i64 { return h.arr[..] }
fn main() -> i64 { return 0 }
""",
            ),
            (
                "aggregate_param_view_post_mutation.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Buffer { buf: Vec[u8] }
struct HeaderView { payload: []u8 }
fn parse_header(b: Buffer, off: i64) -> HeaderView {
    return HeaderView { payload: b.buf.as_slice()[off..b.buf.len()] }
}
fn bad() -> u8 {
    let mut b = Buffer { buf: Vec[u8].new() }
    b.buf.push(42)
    let h = parse_header(b, 0)
    b.buf.clear()
    return h.payload[0]
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, code, src in cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=1, diag_substr=code)

            if ".as_bytes()" in src:
                with self.subTest(case=name, projection="bytes"):
                    self.check_src("bytes_" + name, src.replace(".as_bytes()", ".bytes()"),
                                   expected_rc=1, diag_substr=code)

    # ── KOV-2008: Cursor callback window & row invalidation ──────────────────

    def test_kov2008_positive_row_by_row_batch_copy_field_and_snapshot(self):
        src = """\
import std.bytes.{Bytes}
import std.collections.{Vec}

struct Cursor {
    buf: Vec[u8],
    seq: i64,
}

struct RowView {
    bytes: []u8,
    tag: i64,
}

struct BatchView {
    first: []u8,
    second: []u8,
}

impl Cursor {
    fn next(mut self) -> Option[RowView] {
        if self.seq >= 3 { return None }
        self.buf.clear()
        self.buf.push(builtin.lossy_to[u8](10 + self.seq))
        self.buf.push(builtin.lossy_to[u8](20 + self.seq))
        let tag = self.seq
        self.seq += 1
        return Some(RowView { bytes: self.buf.as_slice(), tag: tag })
    }

    fn next_batch(mut self) -> Option[BatchView] {
        self.buf.clear()
        self.buf.push(1)
        self.buf.push(2)
        self.buf.push(3)
        self.buf.push(4)
        let s = self.buf.as_slice()
        return Some(BatchView { first: s[0..2], second: s[2..4] })
    }

    fn scan(mut self, mut f: scoped @no_suspend mut fn(RowView) -> void) {
        let mut i: i64 = 0
        while i < 2 {
            self.buf.clear()
            self.buf.push(builtin.lossy_to[u8](50 + i))
            f(RowView { bytes: self.buf.as_slice(), tag: i })
            i += 1
        }
    }
}

fn main() -> i64 {
    let mut c = Cursor { buf: Vec[u8].new(), seq: 0 }

    // 1. Legal row-by-row processing: extract independent Copy scalars before advancing!
    let mut sum: i64 = 0
    while true {
        let Some(row) = c.next() else { break }
        let tag = row.tag
        let first_byte = builtin.to[i64](row.bytes[0])
        sum += tag + first_byte
    }
    assert_eq(sum, (0 + 10) + (1 + 11) + (2 + 12))

    // 2. Legal batched processing: both views in the same batch generation coexist.
    let Some(batch) = c.next_batch() else { assert(false); return 1 }
    let batch_sum = builtin.to[i64](batch.first[0]) + builtin.to[i64](batch.second[1])
    assert_eq(batch_sum, 5)

    // 3. Advance after borrow ends + explicit owned snapshots inside scan callback.
    let snap_lens: []mut i64 = [0, 0]
    let snap_first: []mut u8 = [0, 0]
    let cb_sum: []mut i64 = [0]
    let mut visit: @no_suspend mut fn(RowView) -> void = mut |row: RowView| {
        cb_sum[0] += row.tag + builtin.to[i64](row.bytes[0])
        let snap = Bytes.from_slice(row.bytes)
        defer snap.drop()
        snap_lens[row.tag] = snap.len()
        snap_first[row.tag] = snap.as_slice()[0]
    }
    c.scan(mut visit)
    assert_eq(cb_sum[0], (0 + 50) + (1 + 51))
    assert_eq(snap_lens[0], 1)
    assert_eq(snap_lens[1], 1)
    assert_eq(builtin.to[i64](snap_first[0]), 50)
    assert_eq(builtin.to[i64](snap_first[1]), 51)
    // Owned snapshot outside scan also survives subsequent cursor advances!
    let mut c2 = Cursor { buf: Vec[u8].new(), seq: 0 }
    let Some(r_a) = c2.next() else { assert(false); return 1 }
    let owned_snap = Bytes.from_slice(r_a.bytes)
    defer owned_snap.drop()
    let Some(r_b) = c2.next() else { assert(false); return 1 }
    assert_eq(builtin.to[i64](r_b.bytes[0]), 11)
    assert_eq(builtin.to[i64](owned_snap.as_slice()[0]), 10)

    println("KOV2008_POS_OK")
    return 0
}
"""
        self.run_src("kov2008_pos.kova", src, expect_stdout="KOV2008_POS_OK")

    def test_kov2008_negative_cursor_invalidation_and_callback_escapes(self):
        cases = (
            (
                "old_row_after_second_next.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8], pos: i64 }
struct RowView { bytes: []u8, len: i64 }
impl Cursor {
    fn next(mut self) -> Option[RowView] {
        self.buf.clear()
        self.buf.push(1)
        return Some(RowView { bytes: self.buf.as_slice(), len: self.buf.len() })
    }
}
fn bad() -> u8 {
    let mut c = Cursor { buf: Vec[u8].new(), pos: 0 }
    let Some(r1) = c.next() else { return 0 }
    let Some(r2) = c.next() else { return 0 }
    let _ = r2.len
    return r1.bytes[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "pass_by_value_row_does_not_extend_cursor_window.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn next(mut self) -> Option[RowView] {
        self.buf.clear()
        self.buf.push(9)
        return Some(RowView { bytes: self.buf.as_slice() })
    }
}
fn extract_bytes(r: RowView) -> []u8 { return r.bytes }
fn bad() -> u8 {
    let mut c = Cursor { buf: Vec[u8].new() }
    let Some(r1) = c.next() else { return 0 }
    let forwarded = extract_bytes(r1)
    let _ = c.next()
    return forwarded[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "reentrant_cursor_mutation_inside_scan.kova",
                "E0944",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn scan(mut self, mut f: scoped @no_suspend mut fn(RowView) -> void) {
        self.buf.push(7)
        f(RowView { bytes: self.buf.as_slice() })
    }
    fn reset(mut self) { self.buf.clear() }
}
fn bad() {
    let mut c = Cursor { buf: Vec[u8].new() }
    c.scan(|row: RowView| { let _ = row.bytes.len(); c.reset() })
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "callback_writeback_to_outer_binding.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn scan(mut self, mut f: scoped @no_suspend mut fn(RowView) -> void) {
        self.buf.push(7)
        f(RowView { bytes: self.buf.as_slice() })
    }
}
fn bad() -> u8 {
    let mut c = Cursor { buf: Vec[u8].new() }
    let mut saved = RowView { bytes: [] }
    c.scan(|row: RowView| { saved = row })
    return saved.bytes[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "callback_push_into_external_container.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn scan(mut self, mut f: scoped @no_suspend mut fn(RowView) -> void) {
        self.buf.push(7)
        f(RowView { bytes: self.buf.as_slice() })
    }
}
fn bad() -> i64 {
    let mut c = Cursor { buf: Vec[u8].new() }
    let mut out = Vec[RowView].new()
    c.scan(|row: RowView| { out.push(row) })
    return out.len()
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "callback_row_task_escape.kova",
                "E0933",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn scan(mut self, f: scoped @no_suspend fn(RowView) -> void) {
        self.buf.push(7)
        f(RowView { bytes: self.buf.as_slice() })
    }
}
fn bad() {
    let mut c = Cursor { buf: Vec[u8].new() }
    c.scan(|row: RowView| {
        spawn(move || { let _ = row.bytes[0] })
    })
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "callback_return_derived_field_past_window.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn scan_ret(mut self, f: scoped @no_suspend fn(RowView) -> []u8) -> []u8 {
        self.buf.push(7)
        let r = f(RowView { bytes: self.buf.as_slice() })
        self.buf.clear()
        return r
    }
}
fn bad() -> u8 {
    let mut c = Cursor { buf: Vec[u8].new() }
    let leaked = c.scan_ret(|row: RowView| -> []u8 { return row.bytes })
    return leaked[0]
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, code, src in cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=1, diag_substr=code)

    # ── R1 Review Regressions (#6 split_at_mut, #7 non-retaining mut self, #8 two-cursor) ──

    def test_r1_split_at_mut_non_retaining_mut_self_and_two_cursor_source(self):
        # Positive runtime test covering all 3 precision improvements:
        #   #6: disjoint `(a, b)` from `split_at_mut` packed into aggregate `(a, b)`
        #   #7: non-retaining `mut self` method reading `input[0]` does NOT pin `input`'s owner
        #   #8: two-buffer/two-cursor helpers returning view from ONLY arg 0 or ONLY arg 1
        pos_src = """\
import std.collections.{Vec}

struct Holder {
    tag: []u8,
    copied: Vec[u8],
}

impl Holder {
    fn copy_first(mut self, input: []u8) {
        if input.len() > 0 {
            self.copied.push(input[0])
        }
    }
}

struct Cursor {
    buf: Vec[u8],
}

fn first_cursor_view(a: Cursor, b: Cursor) -> []u8 {
    let _ = b.buf.len()
    return a.buf.as_slice()
}

fn second_cursor_view(a: Cursor, b: Cursor) -> []u8 {
    let _ = a.buf.len()
    return b.buf.as_slice()
}

fn main() -> i64 {
    // #6: Disjoint split_at_mut halves packed into a tuple aggregate.
    let mut nums = Vec[i64].new()
    nums.push(1)
    nums.push(2)
    nums.push(3)
    let (left, right) = nums.as_mut_slice().split_at_mut(1)
    let pair = (left, right)
    pair.0[0] = 10
    pair.1[0] = 20
    assert_eq(pair.0[0] + pair.1[0], 30)

    // #7: Non-retaining mut self method on @unique struct holding a slice.
    let init_tag: []u8 = [1, 2]
    let mut h = Holder { tag: init_tag, copied: Vec[u8].new() }
    let mut src = Vec[u8].new()
    src.push(77)
    h.copy_first(src.as_slice())
    src.clear()
    src.push(88)
    assert_eq(builtin.to[i64](h.copied[0]), 77)

    // #8: Two-cursor single-source return allows mutating the unborrowed cursor!
    let mut ca = Cursor { buf: Vec[u8].new() }
    let mut cb = Cursor { buf: Vec[u8].new() }
    ca.buf.push(11)
    cb.buf.push(22)
    let va = first_cursor_view(ca, cb)
    cb.buf.clear()
    assert_eq(builtin.to[i64](va[0]), 11)

    cb.buf.push(33)
    let vb = second_cursor_view(ca, cb)
    ca.buf.clear()
    assert_eq(builtin.to[i64](vb[0]), 33)

    println("R1_PRECISION_POS_OK")
    return 0
}
"""
        self.run_src("r1_precision_pos.kova", pos_src, expect_stdout="R1_PRECISION_POS_OK")

        # Corresponding negative tests verifying soundness is preserved!
        neg_cases = (
            (
                "r1_6_split_at_mut_alias_same_half.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn bad() -> i64 {
    let mut nums = Vec[i64].new()
    nums.push(1)
    nums.push(2)
    let (left, right) = nums.as_mut_slice().split_at_mut(1)
    let _ = right
    let pair = (left, left)
    return pair.0[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_7_retaining_mut_self_still_rejects_owner_mutation.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Sink {
    tag: []u8,
    items: Vec[[]u8],
}
impl Sink {
    fn retain_view(mut self, input: []u8) {
        self.items.push(input)
    }
}
fn bad() -> u8 {
    let mut sink = Sink { tag: [], items: Vec[[]u8].new() }
    let mut src = Vec[u8].new()
    src.push(5)
    sink.retain_view(src.as_slice())
    src.clear()
    return sink.items[0][0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_8_two_cursor_mutate_borrowed_first_still_rejected.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
fn first_cursor_view(a: Cursor, b: Cursor) -> []u8 {
    let _ = b.buf.len()
    return a.buf.as_slice()
}
fn bad() -> u8 {
    let mut ca = Cursor { buf: Vec[u8].new() }
    let mut cb = Cursor { buf: Vec[u8].new() }
    ca.buf.push(11)
    cb.buf.push(22)
    let va = first_cursor_view(ca, cb)
    ca.buf.clear()
    return va[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_8_two_cursor_mutate_borrowed_second_still_rejected.kova",
                "E0712",
                """\
import std.collections.{Vec}
struct Cursor { buf: Vec[u8] }
fn second_cursor_view(a: Cursor, b: Cursor) -> []u8 {
    let _ = a.buf.len()
    return b.buf.as_slice()
}
fn bad() -> u8 {
    let mut ca = Cursor { buf: Vec[u8].new() }
    let mut cb = Cursor { buf: Vec[u8].new() }
    ca.buf.push(11)
    cb.buf.push(22)
    let vb = second_cursor_view(ca, cb)
    cb.buf.clear()
    return vb[0]
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, code, src in neg_cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=1, diag_substr=code)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and not sys.argv[1].startswith("-"):
        KOVA_BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
