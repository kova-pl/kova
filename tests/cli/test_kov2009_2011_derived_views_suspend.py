"""Mega-PR 2B Live Compiler & Multi-Package Tests: KOV-2009 (Derived Views Across
Packages, Option/Result Pattern Projection, Container Storage & v5 Summaries)
and KOV-2011 (Cross-Suspend Views & Scope Settlement Matrix).
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "mega-2b" / "kova.exe")).resolve()


class Kov2009And2011DerivedViewsSuspendTests(unittest.TestCase):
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
            "KOVA_CGU_JOBS": "1",
            "KOVA_QUERY_JOBS": "1",
            "KEEL_CGU_JOBS": "1",
        }

    def run_kova(self, *args, cwd=ROOT, expected_rc=0, timeout=240):
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        self.assertEqual(
            res.returncode,
            expected_rc,
            f"cmd={args}\nrc={res.returncode} (expected {expected_rc})\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        return res

    def check_src(self, name: str, src: str, expected_rc: int = 0, diag_substr: str = ""):
        with tempfile.TemporaryDirectory(prefix="mega2b-2009-2011-") as td:
            p = Path(td) / name
            p.write_text(src, encoding="utf-8")
            res = self.run_kova("check", p, expected_rc=expected_rc)
            if diag_substr:
                self.assertIn(diag_substr, res.stdout + res.stderr)
            return res

    # ── KOV-2004/2008/2009/2011 pure-Kova Stage-1 conformance engine ─────────

    def test_stage1_borrow_views_conformance_engine(self):
        fixture = ROOT / "tests" / "stage1_conformance" / "kov2004_2008_2009_2011_borrow_views_test.kova"
        res = self.run_kova("run", "--opt=0", fixture, timeout=600)
        self.assertIn("kov2004_2008_2009_2011_borrow_views_test PASS", res.stdout)

    # ── KOV-2009: Multi-package derived view & Result/Option pattern projection

    def test_kov2009_cross_pkg_cursor_row_header_payload_and_negatives(self):
        """Separate pkg_a -> pkg_b -> pkg_c: Cursor -> RowView -> header.payload -> []u8
        through Option/Result & generic wrappers, plus cross-pkg post-move/reallocation negatives.
        """
        with tempfile.TemporaryDirectory(prefix="kov2009-xpkg-") as td:
            ws = Path(td)
            (ws / "mod.kova").write_text('Mod { name: "xpkg_views", paths: ["src"] }\n', encoding="utf-8")
            (ws / "src" / "pkg_a").mkdir(parents=True)
            (ws / "src" / "pkg_b").mkdir(parents=True)

            pkg_a = ws / "src" / "pkg_a" / "pkg_a.kova"
            pkg_a.write_text("""\
package pkg_a

import std.collections.{Vec}

pub struct HeaderView {
    pub tag: i64,
    pub payload: []u8,
}

pub struct RowView {
    pub header: HeaderView,
    pub row_id: i64,
}

pub struct RowCursor {
    buf: Vec[u8],
    seq: i64,
}

impl RowCursor {
    pub fn new() -> RowCursor {
        return RowCursor { buf: Vec[u8].new(), seq: 0 }
    }

    pub fn push_byte(mut self, b: u8) {
        self.buf.push(b)
    }

    pub fn next_row(mut self, fail: bool) -> Result[Option[RowView], i64] {
        if fail { return Err(42) }
        if self.buf.len() < 4 { return Ok(None) }
        let tag = self.seq
        self.seq += 1
        let row_id = self.seq
        let s = self.buf.as_slice()
        let hdr = HeaderView { tag: tag, payload: s[1..self.buf.len()] }
        return Ok(Some(RowView { header: hdr, row_id: row_id }))
    }

    pub fn current_opt(self) -> Option[HeaderView] {
        if self.buf.len() < 2 { return None }
        return Some(HeaderView { tag: self.seq, payload: self.buf.as_slice()[0..2] })
    }

    pub fn grow_and_reallocate(mut self) {
        let mut i: i64 = 0
        while i < 64 {
            self.buf.push(99)
            i += 1
        }
    }
}

pub fn consume_cursor(move c: RowCursor) -> i64 {
    return c.seq
}
""", encoding="utf-8")

            pkg_b = ws / "src" / "pkg_b" / "pkg_b.kova"
            pkg_b.write_text("""\
package pkg_b

import pkg_a.{HeaderView, RowCursor, RowView, consume_cursor}

pub fn passthrough[T](x: T) -> T {
    return x
}

pub fn extract_payload_result(mut c: RowCursor, fail: bool) -> Result[Option[[]u8], i64] {
    let nested = c.next_row(fail)?
    match nested {
        Some(row) => return Ok(Some(passthrough[[]u8](row.header.payload))),
        None => return Ok(None),
    }
}

pub fn opt_header_view(c: RowCursor) -> Option[HeaderView] {
    return c.current_opt()
}

pub fn drop_cursor(move c: RowCursor) -> i64 {
    return consume_cursor(move c)
}
""", encoding="utf-8")

            # Positive consumer pkg_c: nested Option/Result match + Ok preserves offset + Err fabricates no borrow!
            pkg_c = ws / "src" / "main.kova"
            pkg_c.write_text("""\
package main

import pkg_a.{RowCursor}
import pkg_b.{extract_payload_result, opt_header_view, drop_cursor}

fn main() -> i64 {
    let mut c = RowCursor.new()
    c.push_byte(10)
    c.push_byte(20)
    c.push_byte(30)
    c.push_byte(40)

    // 1. Nested Result[Option[[]u8], i64] Ok/Some preserves parent source & relative offset [1..4].
    let r_ok = extract_payload_result(mut c, false)
    let mut first_payload: i64 = 0
    match r_ok {
        Ok(Some(bytes)) => {
            assert_eq(bytes.len(), 3)
            first_payload = builtin.to[i64](bytes[0]) + builtin.to[i64](bytes[2])
        },
        Ok(None) => assert(false),
        Err(_) => assert(false),
    }
    assert_eq(first_payload, 60)

    // 2. Pure Err branch fabricates NO borrow: mutating/reallocation inside Err arm is legal!
    let r_err = extract_payload_result(mut c, true)
    let mut err_code: i64 = 0
    match r_err {
        Ok(_) => assert(false),
        Err(code) => {
            c.grow_and_reallocate()
            err_code = code
        },
    }
    assert_eq(err_code, 42)

    // 3. Cross-package Option[HeaderView] destructure valid while owner untouched.
    let mut tag_byte: i64 = 0
    match opt_header_view(c) {
        Some(hdr) => {
            tag_byte = builtin.to[i64](hdr.payload[0])
        },
        None => assert(false),
    }
    assert_eq(tag_byte, 10)
    let _ = drop_cursor(move c)

    println("KOV2009_XPKG_OK")
    return 0
}
""", encoding="utf-8")

            bmeta_a = self.run_kova("check", pkg_a, "--emit-bmeta", cwd=ws)
            doc_a = json.loads(bmeta_a.stdout)
            self.assertIn("summary", doc_a)
            self.run_kova("check", pkg_b, cwd=ws)
            run_c = self.run_kova("run", "--opt=0", pkg_c, cwd=ws)
            self.assertIn("KOV2009_XPKG_OK", run_c.stdout)

            # Negative 1: Cross-pkg Option[HeaderView] destructured, then owner MOVED before use!
            neg_move = ws / "src" / "neg_xpkg_move.kova"
            neg_move.write_text("""\
package neg_xpkg_move
import pkg_a.{RowCursor}
import pkg_b.{opt_header_view, drop_cursor}
fn main() -> i64 {
    let mut c = RowCursor.new()
    c.push_byte(1)
    c.push_byte(2)
    match opt_header_view(c) {
        Some(hdr) => {
            let _ = drop_cursor(move c)
            return builtin.to[i64](hdr.payload[0])
        },
        None => return 0,
    }
}
""", encoding="utf-8")
            res_m = self.run_kova("check", neg_move, cwd=ws, expected_rc=1)
            self.assertIn("E0712", res_m.stdout + res_m.stderr)
            neg_move.unlink()

            # Negative 2: Cross-pkg Option[HeaderView] destructured, then owner REALLOCATED/GROWN before use!
            neg_grow = ws / "src" / "neg_xpkg_grow.kova"
            neg_grow.write_text("""\
package neg_xpkg_grow
import pkg_a.{RowCursor}
import pkg_b.{opt_header_view}
fn main() -> i64 {
    let mut c = RowCursor.new()
    c.push_byte(1)
    c.push_byte(2)
    match opt_header_view(c) {
        Some(hdr) => {
            c.grow_and_reallocate()
            return builtin.to[i64](hdr.payload[0])
        },
        None => return 0,
    }
}
""", encoding="utf-8")
            res_g = self.run_kova("check", neg_grow, cwd=ws, expected_rc=1)
            self.assertIn("E0712", res_g.stdout + res_g.stderr)
            neg_grow.unlink()

            # Negative 3: Cross-pkg Result[Option[[]u8], i64] Ok arm mutated before reading derived byte slice!
            neg_res_ok = ws / "src" / "neg_xpkg_res_ok.kova"
            neg_res_ok.write_text("""\
package neg_xpkg_res_ok
import pkg_a.{RowCursor}
import pkg_b.{extract_payload_result}
fn main() -> i64 {
    let mut c = RowCursor.new()
    c.push_byte(1)
    c.push_byte(2)
    c.push_byte(3)
    c.push_byte(4)
    match extract_payload_result(mut c, false) {
        Ok(Some(bytes)) => {
            c.grow_and_reallocate()
            return builtin.to[i64](bytes[0])
        },
        _ => return 0,
    }
}
""", encoding="utf-8")
            res_ok = self.run_kova("check", neg_res_ok, cwd=ws, expected_rc=1)
            self.assertIn("E0712", res_ok.stdout + res_ok.stderr)
            neg_res_ok.unlink()

    def test_kov2009_container_storage_and_result_text_subrange_negatives(self):
        cases = (
            (
                "container_escape_local_view.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn bad() -> Vec[[]u8] {
    let mut out = Vec[[]u8].new()
    let s = "local-str"
    out.push(s.as_bytes())
    return out
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "container_push_view_then_rebind_owner.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn bad() -> u8 {
    let mut out = Vec[[]u8].new()
    let mut s = "hello"
    out.push(s.as_bytes())
    s = "world"
    return out[0][0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "container_push_view_then_grow_vec.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn bad() -> u8 {
    let mut out = Vec[[]u8].new()
    let mut buf = Vec[u8].new()
    buf.push(7)
    out.push(buf.as_slice())
    let mut i: i64 = 0
    while i < 64 {
        buf.push(9)
        i += 1
    }
    return out[0][0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "result_ok_subrange_post_mutation.kova",
                "E0712",
                """\
import std.collections.{Vec}
fn try_slice(v: Vec[u8], fail: bool) -> Result[[]u8, i64] {
    if fail { return Err(1) }
    return Ok(v.as_slice())
}
fn bad() -> u8 {
    let mut v = Vec[u8].new()
    v.push(5)
    let r = try_slice(v, false)
    match r {
        Ok(s) => {
            v.clear()
            return s[0]
        },
        Err(_) => return 0,
    }
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, code, src in cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=1, diag_substr=code)

    # ── KOV-2011: Cross-suspend views & scope settlement ─────────────────────

    def test_kov2011_positive_check_only_nosuspend_and_owned_snapshot_across_suspend(self):
        cases = (
            (
                "check_only_nosuspend_with_live_view.kova",
                """\
fn poll_check(cb: @no_suspend fn() -> i64) -> i64 {
    let s = "hello-view"
    let v = s.as_bytes()
    let n = cb()
    return n + builtin.to[i64](v[0])
}
fn main() -> i64 { return poll_check(|| -> i64 { return 1 }) }
""",
            ),
            (
                "independent_owned_snapshot_across_suspend.kova",
                """\
import std.bytes.{Bytes}
extern "C" fn keel_coro_yield()
fn ok() -> u8 {
    let s = "hello-snapshot"
    let snap = Bytes.from_slice(s.as_bytes())
    defer snap.drop()
    unsafe { keel_coro_yield() }
    return snap.as_slice()[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "copy_scalar_extracted_before_suspend.kova",
                """\
extern "C" fn keel_coro_yield()
fn ok() -> u8 {
    let s = "hello-scalar"
    let first = s.as_bytes()[0]
    unsafe { keel_coro_yield() }
    return first
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=0)

    def test_kov2011_negative_views_and_closures_across_suspend_or_task_scope(self):
        cases = (
            (
                "short_string_view_across_suspend.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn bad() -> u8 {
    let s = "hello"
    let v = s.as_bytes()
    unsafe { keel_coro_yield() }
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "exclusive_mut_view_across_suspend.kova",
                "E0912",
                """\
import std.collections.{Vec}
extern "C" fn keel_coro_yield()
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let m = v.as_mut_slice()
    unsafe { keel_coro_yield() }
    m[0] = 2
    return m[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "borrowed_cursor_row_view_across_suspend.kova",
                "E0912",
                """\
import std.collections.{Vec}
extern "C" fn keel_coro_yield()
struct Cursor { buf: Vec[u8] }
struct RowView { bytes: []u8 }
impl Cursor {
    fn next(mut self) -> Option[RowView] {
        self.buf.push(7)
        return Some(RowView { bytes: self.buf.as_slice() })
    }
}
fn bad() -> u8 {
    let mut c = Cursor { buf: Vec[u8].new() }
    let Some(row) = c.next() else { return 0 }
    unsafe { keel_coro_yield() }
    return row.bytes[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "unknown_indirect_call_may_suspend_with_live_view.kova",
                "E0912",
                """\
fn bad(cb: fn() -> void) -> u8 {
    let s = "hello"
    let v = s.as_bytes()
    cb()
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "short_view_in_closure_spawn_escape.kova",
                "E0712",
                """\
fn bad() {
    let s = "hello"
    let v = s.as_bytes()
    spawn(move || { let _ = v[0] })
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "short_view_in_closure_taskscope_spawn_rejected.kova",
                "E0712",
                """\
import std.task.{TaskMgr, TaskScope}
import std.time.{Deadline}
fn bad() {
    let mgr = TaskMgr.local(1)
    defer mgr.destroy()
    let scope = TaskScope.new(mgr, Deadline.none())
    defer scope.destroy()
    let s = "hello"
    let v = s.as_bytes()
    let _ = scope.spawn(move || { let _ = v[0] })
}
fn main() -> i64 { return 0 }
""",
            ),
        )
        for name, code, src in cases:
            with self.subTest(case=name):
                self.check_src(name, src, expected_rc=1, diag_substr=code)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and not sys.argv[1].startswith("-"):
        KOVA_BIN = Path(sys.argv.pop(1)).resolve()
    unittest.main()
