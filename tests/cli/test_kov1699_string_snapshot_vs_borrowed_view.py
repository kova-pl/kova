"""Regression tests for KOV-1699: independent String snapshots vs borrowed views."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]


class StringSnapshotVsBorrowedViewTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="kova-kov1699-")))
        self.kova = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.env = os.environ.copy()
        self.env.setdefault("KOVA_STD_DIR", str(ROOT / "std"))
        self.env.setdefault("KEEL_STD_DIR", str(ROOT / "std"))

    def _write(self, name: str, src: str) -> Path:
        path = self.directory / name
        path.write_text(src, encoding="utf-8")
        return path

    def _run_kova(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.kova), *args],
            cwd=str(self.directory),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def _assert_check_ok(self, name: str, src: str):
        path = self._write(name, src)
        res = self._run_kova("check", str(path))
        self.assertEqual(
            res.returncode,
            0,
            f"{name} unexpectedly failed:\nstdout={res.stdout}\nstderr={res.stderr}",
        )

    def _assert_e0712(self, name: str, src: str, expected_substr: str = ""):
        path = self._write(name, src)
        res = self._run_kova("check", "--format=json", str(path))
        self.assertEqual(
            res.returncode,
            1,
            f"{name} unexpectedly succeeded (expected E0712):\nstdout={res.stdout}\nstderr={res.stderr}",
        )
        payload = json.loads(res.stdout)
        diags = payload["targets"][0]["diagnostics"]
        self.assertTrue(
            any(
                d["code"] == "E0712" and (not expected_substr or expected_substr in d["message"])
                for d in diags
            ),
            f"{name}: expected E0712 ({expected_substr!r}), got: {diags}",
        )

    def test_positive_buf_snapshots_run_cleanly_under_sanitize_mem(self):
        src = self._write(
            "buf_snapshots.kova",
            """
import std.fmt.{Buf}
import std.mem.{ScopeArena}
import std.bytes.bytesize.{ByteSize}

fn step_flow() -> String {
    let mut buf = Buf.new()
    buf.push_str("step-1")
    let snap = buf.as_str()
    buf.clear()
    buf.push_str("step-2")
    return snap + ":" + buf.into_string()
}

fn direct_as_str() -> String {
    let mut buf = Buf.new()
    buf.push_str("direct-return-snapshot-longer-than-22-bytes-0123456789")
    return buf.as_str()
}

fn rvalue_as_str() -> String {
    return Buf.new().as_str()
}

fn main() {
    assert_eq(step_flow(), "step-1:step-2")
    assert_eq(direct_as_str(), "direct-return-snapshot-longer-than-22-bytes-0123456789")
    assert_eq(rvalue_as_str(), "")
    let arena = ScopeArena.new("cli1699", ByteSize.kb(64) catch { assert(false); return }) catch {
        assert(false)
        return
    }
    let out: String = with (mem: arena) {
        let mut buf = Buf.new()
        buf.push_str("arena-snap-longer-than-22-bytes-0123456789")
        let snap = buf.as_str()
        buf.clear()
        buf.push_str("arena-overwrite-longer-than-22-bytes-9876543210")
        buf.drop()
        snap
    }
    arena.drop()
    assert_eq(out, "arena-snap-longer-than-22-bytes-0123456789")
    println("KOV1699_POS_OK")
}
""",
        )
        res = self._run_kova("run", "--sanitize=mem", str(src))
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("KOV1699_POS_OK", res.stdout)

    def test_shared_cursor_results_keep_backing_storage_live(self):
        source = """
import std.json.{JsonSliceCursor}

fn probe() -> u8 {
    let raw: []mut u8 = [34, 97, 34]
    let [..input] = raw[0..3]
    let scratch: []mut u8 = [0, 0, 0]
    let mut cursor = JsonSliceCursor { input: input }
    let decoded = cursor.read_slice_into_scratch(scratch)
    ACTION
    return match decoded { Ok(bytes) => bytes[0], Err(_) => 0 }
}
"""
        self._assert_check_ok("state.kova", source.replace("ACTION", "let _ = cursor.expect_eof()"))
        for owner in ("input", "raw", "scratch"):
            with self.subTest(owner=owner):
                self._assert_e0712(f"{owner}.kova", source.replace("ACTION", f"{owner}[0] = 9"))

    def test_positive_non_escaping_and_param_views_still_allowed(self):
        cases = (
            (
                "local_rvalue_as_bytes.kova",
                'fn use_local() -> u8 { let b = "abc".as_bytes(); return b[0] }\n',
            ),
            (
                "slice_literal_return.kova",
                "fn ok() -> []i64 { return [1, 2, 3] }\n",
            ),
            (
                "param_vec_as_slice.kova",
                "import std.collections.{Vec}\nfn view(v: Vec[i64]) -> []i64 { return v.as_slice() }\n",
            ),
            (
                "param_wrap_passthrough.kova",
                """
struct Wrap { data: []i64 }
fn wrap(data: []i64) -> Wrap { return Wrap { data: data } }
fn pass(items: []i64) -> Wrap { return wrap(items) }
fn slice_wrapped_param(items: []i64) -> []i64 { return (Wrap { data: items }).data[0..1] }
""",
            ),
            (
                "cursor_advances_before_view.kova",
                """
struct Cursor { data: []u8, pos: i64 }
struct Tok { span: []u8 }
impl Cursor {
    fn next(mut self) -> Tok {
        let p = self.pos
        self.pos += 1
        return Tok { span: self.data[p..p + 1] }
    }
}
fn parse(input: []u8) -> i64 {
    let mut cur = Cursor { data: input, pos: 0 }
    let t1 = cur.next()
    let t2 = cur.next()
    return t1.span.len() + t2.span.len()
}
""",
            ),
            (
                "slice_literal_subslice_and_id.kova",
                """
import std.core.slice.{subslice}
fn id_i64(a: []i64) -> []i64 { return a }
fn id_str(a: []String) -> []String { return a }
fn ok_subslice() -> Option[[]i64] { return subslice([1, 2, 3], 0, 2) }
fn ok_id_lit() -> []i64 { return id_i64([1, 2, 3]) }
fn ok_id_str() -> []String { return id_str(["a", "b"]) }
fn ok_id_scalar_local(x: i64) -> []i64 { return id_i64([x, 2, 3]) }
fn ok_if_slice_lit(cond: bool, p: []i64) -> []i64 { return (if cond { p } else { [1, 2, 3] })[0..1] }
fn ok_typed_slice_lit() -> []i64 { let xs: []i64 = [1, 2, 3]; return xs[0..2] }
fn ok_slice_lit_param_bytes(p: []u8) -> [][]u8 { let xs: [][]u8 = [p]; return xs[0..1] }
""",
            ),
            (
                "option_result_slice_unwraps.kova",
                """
import std.core.slice.{subslice}
fn id_i64(a: []i64) -> []i64 { return a }
fn ok_some_orelse(p: []i64, q: []i64) -> []i64 { return (Some(p) ?? q)[0..1] }
fn ok_none_orelse(p: []i64) -> []i64 { return (None ?? p)[0..1] }
fn ok_none_subslice(p: []i64) -> Option[[]i64] { return subslice(None ?? p, 0, 1) }
fn ok_some_try(p: []i64) -> Option[[]i64] { return Some((Some(p)?)[0..1]) }
fn ok_result_catch(p: []i64, q: []i64) -> []i64 { return (Ok[[]i64, i64](p) catch { q })[0..1] }
fn ok_id_some_orelse(p: []i64, q: []i64) -> []i64 { return id_i64(Some(p) ?? q) }
fn ok_mut_tuple_subslice_return(s: []mut i64) -> []mut i64 { return (s, 1).0[0..1] }
fn ok_mut_some_try_return(s: []mut i64) -> Option[[]mut i64] { return Some((Some(s)?)[0..1]) }
""",
            ),
            (
                "std_cli_bufreader_and_json_cursor_patterns.kova",
                """
import std.cli.{Command, Opt}
import std.io.{BufReader, IoErr, Reader}
import std.json.{JsonSliceCursor}

fn ok_cli_builder() -> Command {
    return Command.new("demo")
        .global_opt(Opt.flag("verbose"))
        .opt(Opt.str("output"))
}

struct SpyReader {
    stats: []mut i64,
    done: bool,
}

impl Reader for SpyReader {
    fn read(mut self, dst: []mut u8) -> Result[usize, IoErr] {
        if self.done { return Ok(0) }
        self.done = true
        self.stats[0] += 1
        dst[0] = 65
        return Ok(1)
    }
}

fn ok_bufreader_spy() -> i64 {
    let stats: []mut i64 = [0]
    let inner = SpyReader { stats: stats, done: false }
    let mut reader = BufReader[SpyReader].new(inner, 16)
    defer reader.drop()
    let _ = reader.read_byte()
    return stats[0]
}

fn ok_dual_json_cursor() -> bool {
    let raw: []mut u8 = [34, 97, 34]
    let [..input] = raw[0..3]
    let mut unesc = JsonSliceCursor { input: input }
    let unesc_res = unesc.read_slice_unescaped()
    let mut sk = JsonSliceCursor { input: input }
    let _ = sk.skip_value()
    match unesc_res {
        Ok(_) => return true,
        Err(_) => return false,
    }
}
""",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self._assert_check_ok(name, src)

    def test_negative_owner_mutation_drop_consume_while_view_borrowed(self):
        cases = (
            (
                "vec_mutate_while_borrowed.kova",
                """
import std.collections.{Vec}
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_slice()
    v.push(2)
    return s[0]
}
""",
            ),
            (
                "vec_drop_while_borrowed.kova",
                """
import std.collections.{Vec}
fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let s = v.as_slice()
    v.drop()
    return s[0]
}
""",
            ),
            (
                "bytes_clear_while_borrowed.kova",
                """
import std.bytes.{Bytes}
fn bad() -> u8 {
    let mut b = Bytes.from_str("hello") catch { return 0 }
    let s = b.as_slice()
    b.clear()
    return s[0]
}
""",
            ),
            (
                "bytes_drop_while_borrowed.kova",
                """
import std.bytes.{Bytes}
fn bad() -> u8 {
    let b = Bytes.from_str("hello") catch { return 0 }
    let s = b.as_slice()
    b.drop()
    return s[0]
}
""",
            ),
            (
                "memwriter_clear_while_borrowed.kova",
                """
import std.io.{MemoryWriter}
fn bad() -> u8 {
    let mut w = MemoryWriter.new()
    let _ = w.write("hello".as_bytes())
    let s = w.as_slice()
    w.clear()
    return s[0]
}
""",
            ),
            (
                "memwriter_into_bytes_while_borrowed.kova",
                """
import std.io.{MemoryWriter}
fn bad() -> u8 {
    let mut w = MemoryWriter.new()
    let _ = w.write("hello".as_bytes())
    let s = w.as_slice()
    let _owned = w.into_bytes()
    return s[0]
}
""",
            ),
            (
                "string_reassign_while_as_bytes_borrowed.kova",
                """
fn bad() -> u8 {
    let mut s = "hello"
    let b = s.as_bytes()
    s = "world"
    return b[0]
}
""",
            ),
            (
                "field_ref_mutate_while_borrowed.kova",
                """
struct S { pub x: i64 }
fn bad() -> i64 {
    let mut s = S { x: 42 }
    let f = field(S.x)
    let r = f.borrow(s)
    s.x = 99
    return *r
}
""",
            ),
            (
                "mut_slice_tuple_proj_alias.kova",
                "fn bad(s: []mut i64) -> i64 { let sub = (s, 1).0; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_struct_proj_alias.kova",
                "struct W { m: []mut i64 }\nfn bad(s: []mut i64) -> i64 { let sub = (W { m: s }).m; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_array_index_alias.kova",
                "fn bad(s: []mut i64) -> i64 { let sub = ([s])[0]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_tuple_subslice_alias.kova",
                "fn bad(s: []mut i64) -> i64 { let sub = (s, 1).0[0..1]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_struct_subslice_alias.kova",
                "struct W { m: []mut i64 }\nfn bad(s: []mut i64) -> i64 { let sub = (W { m: s }).m[0..1]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_array_subslice_alias.kova",
                "fn bad(s: []mut i64) -> i64 { let sub = ([s])[0][0..1]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_some_orelse_subslice_alias.kova",
                "fn bad(s: []mut i64, q: []mut i64) -> i64 { let sub = (Some(s) ?? q)[0..1]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_some_try_subslice_alias.kova",
                "fn bad(s: []mut i64) -> Option[i64] { let sub = (Some(s)?)[0..1]; s[0] = 99; return Some(sub[0]) }\n",
            ),
            (
                "mut_slice_result_catch_subslice_alias.kova",
                "fn bad(s: []mut i64, q: []mut i64) -> i64 { let sub = (Ok[[]mut i64, i64](s) catch { q })[0..1]; s[0] = 99; return sub[0] }\n",
            ),
            (
                "mut_slice_wrapper_call_alias.kova",
                "struct W { m: []mut i64 }\nfn wrap_mut(s: []mut i64) -> W { return W { m: s } }\nfn bad(s: []mut i64) -> i64 { let w = wrap_mut(s); s[0] = 99; return w.m[0] }\n",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self._assert_e0712(name, src)

    def test_negative_local_and_move_param_view_escapes(self):
        cases = (
            (
                "vec_local_escape.kova",
                "import std.collections.{Vec}\nfn leak() -> []i64 { let mut v = Vec[i64].new(); v.push(1); return v.as_slice() }\n",
            ),
            (
                "vec_move_param_escape.kova",
                "import std.collections.{Vec}\nfn leak(move v: Vec[i64]) -> []i64 { return v.as_slice() }\n",
            ),
            (
                "bytes_local_escape.kova",
                'import std.bytes.{Bytes}\nfn leak() -> []u8 { let b = Bytes.from_str("hi") catch { return [] }; return b.as_slice() }\n',
            ),
            (
                "bytes_move_param_escape.kova",
                "import std.bytes.{Bytes}\nfn leak(move b: Bytes) -> []u8 { return b.as_slice() }\n",
            ),
            (
                "memwriter_local_escape.kova",
                'import std.io.{MemoryWriter}\nfn leak() -> []u8 { let mut w = MemoryWriter.new(); let _ = w.write("hi".as_bytes()); return w.as_slice() }\n',
            ),
            (
                "memwriter_move_param_escape.kova",
                "import std.io.{MemoryWriter}\nfn leak(move w: MemoryWriter) -> []u8 { return w.as_slice() }\n",
            ),
            (
                "string_local_as_bytes_escape.kova",
                'fn leak() -> []u8 { let s = "hello"; return s.as_bytes() }\n',
            ),
            (
                "string_param_as_bytes_escape.kova",
                "fn leak(s: String) -> []u8 { return s.as_bytes() }\n",
            ),
            (
                "field_ref_local_escape.kova",
                "struct S { pub x: i64 }\nfn leak() -> ref i64 { let s = S { x: 42 }; let f = field(S.x); return f.borrow(s) }\n",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self._assert_e0712(name, src)

    def test_negative_temporary_rvalue_view_escapes(self):
        cases = (
            ("str_lit_as_bytes_return.kova", 'fn leak() -> []u8 { return "abc".as_bytes() }\n'),
            ("str_lit_as_bytes_let.kova", 'fn leak() -> []u8 { let b = "abc".as_bytes(); return b }\n'),
            ("str_lit_as_bytes_tail.kova", 'fn leak() -> []u8 { "abc".as_bytes() }\n'),
            ("str_lit_as_bytes_subslice.kova", 'fn leak() -> []u8 { return "abc".as_bytes()[0..2] }\n'),
            ("str_concat_as_bytes.kova", "fn leak(a: String, b: String) -> []u8 { return (a + b).as_bytes() }\n"),
            ("str_template_as_bytes.kova", 'fn leak(n: i64) -> []u8 { return f"val={n}".as_bytes() }\n'),
            (
                "buf_as_str_then_as_bytes_direct.kova",
                'import std.fmt.{Buf}\nfn leak() -> []u8 { let mut b = Buf.new(); b.push_str("hi"); return b.as_str().as_bytes() }\n',
            ),
            (
                "buf_as_str_then_as_bytes_param.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf) -> []u8 { return b.as_str().as_bytes() }\n",
            ),
            (
                "buf_as_str_then_as_bytes_let.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf) -> []u8 { let v = b.as_str().as_bytes(); return v }\n",
            ),
            (
                "buf_as_str_then_as_bytes_2hop.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf) -> []u8 { let v = b.as_str().as_bytes(); let w = v[0..1]; return w }\n",
            ),
            (
                "buf_as_str_then_as_bytes_reassign.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf, p: []u8) -> []u8 { let mut v = p; v = b.as_str().as_bytes(); return v }\n",
            ),
            (
                "buf_as_str_then_as_bytes_if.kova",
                "import std.fmt.{Buf}\nfn leak(cond: bool, b: Buf, p: []u8) -> []u8 { return if cond { p } else { b.as_str().as_bytes() } }\n",
            ),
            (
                "buf_as_str_then_as_bytes_opt.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf) -> Option[[]u8] { return Some(b.as_str().as_bytes()) }\n",
            ),
            (
                "buf_as_str_then_as_bytes_if_let.kova",
                "import std.fmt.{Buf}\nfn leak(b: Buf) -> []u8 { if let Some(v) = Some(b.as_str().as_bytes()) { return v }; return [] }\n",
            ),
            (
                "vec_rvalue_as_slice.kova",
                "import std.collections.{Vec}\nfn leak() -> []i64 { return Vec[i64].new().as_slice() }\n",
            ),
            (
                "vec_rvalue_as_slice_let.kova",
                "import std.collections.{Vec}\nfn leak() -> []i64 { let s = Vec[i64].new().as_slice(); return s }\n",
            ),
            (
                "bytes_rvalue_as_slice.kova",
                'import std.bytes.{Bytes}\nfn leak() -> []u8 { return (Bytes.from_str("hi") catch { return [] }).as_slice() }\n',
            ),
            (
                "memwriter_rvalue_as_slice.kova",
                "import std.io.{MemoryWriter}\nfn leak() -> []u8 { return MemoryWriter.new().as_slice() }\n",
            ),
            ("array_lit_subslice.kova", "fn leak() -> []i64 { return [1, 2, 3][..] }\n"),
            ("array_lit_subslice_let.kova", "fn leak() -> []i64 { let s = [1, 2, 3][..]; return s }\n"),
            (
                "struct_lit_arr_subslice.kova",
                "struct H { arr: [2]i64 }\nfn leak() -> []i64 { return (H { arr: [1, 2] }).arr[..] }\n",
            ),
            (
                "field_ref_rvalue_escape.kova",
                "struct S { pub x: i64 }\nfn make() -> S { return S { x: 42 } }\nfn leak() -> ref i64 { let f = field(S.x); return f.borrow(make()) }\n",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self._assert_e0712(name, src)

    def test_negative_wrapper_call_view_escapes(self):
        cases = (
            (
                "wrap_local_str_bytes.kova",
                """
struct Wrap { data: []u8 }
fn wrap(data: []u8) -> Wrap { return Wrap { data: data } }
fn leak() -> Wrap {
    let s = "abc"
    return wrap(s.as_bytes())
}
""",
            ),
            (
                "wrap_local_vec_slice.kova",
                """
import std.collections.{Vec}
struct Wrap { data: []i64 }
fn wrap(data: []i64) -> Wrap { return Wrap { data: data } }
fn leak() -> Wrap {
    let mut v = Vec[i64].new()
    v.push(1)
    return wrap(v.as_slice())
}
""",
            ),
            (
                "wrap_local_arr_slice.kova",
                """
struct View { items: []i64 }
fn wrap(items: []i64) -> View { return View { items: items } }
fn leak() -> View {
    let items: [2]i64 = [10, 20]
    return wrap(items[..])
}
""",
            ),
            (
                "wrap_rvalue_buf_bytes_subslice.kova",
                """
import std.fmt.{Buf}
struct Wrap { data: []u8 }
fn wrap(data: []u8) -> Wrap { return Wrap { data: data } }
fn leak(b: Buf) -> []u8 {
    return wrap(b.as_str().as_bytes()).data[0..1]
}
""",
            ),
            (
                "field_borrow_rvalue_slice_carrier_struct.kova",
                """
struct S { pub x: i64, view: []u8 }
fn make(p: []u8) -> S { return S { x: 7, view: p } }
fn leak(p: []u8) -> ref[i64] {
    let f = field(S.x)
    return f.borrow(make(p))
}
""",
            ),
            (
                "cursor_local_array_escape.kova",
                """
struct Cursor { data: []u8, pos: i64 }
struct Tok { span: []u8 }
impl Cursor {
    fn next(mut self) -> Tok {
        let p = self.pos
        self.pos += 1
        return Tok { span: self.data[p..p + 1] }
    }
}
fn leak() -> Tok {
    let buf: [4]u8 = [1, 2, 3, 4]
    let mut cur = Cursor { data: buf[..], pos: 0 }
    return cur.next()
}
""",
            ),
            (
                "option_temp_bytes_unwrap_escape.kova",
                'fn leak(p: []u8) -> []u8 { return (Some("abc".as_bytes()) ?? p)[0..1] }\n',
            ),
            (
                "option_temp_string_as_bytes_escape.kova",
                'fn leak(s: String) -> []u8 { return (Some("abc") ?? s).as_bytes() }\n',
            ),
            (
                "slice_lit_of_temp_bytes_escape.kova",
                'fn id(a: [][]u8) -> [][]u8 { return a }\nfn leak() -> [][]u8 { return id(["abc".as_bytes()]) }\n',
            ),
            (
                "typed_slice_lit_holding_temp_bytes_escape.kova",
                """
import std.fmt.{Buf}
fn leak() -> []u8 {
    let mut b = Buf.new()
    b.push_str("abc")
    let xs: [][]u8 = [b.as_str().as_bytes()]
    return xs[0]
}
""",
            ),
            (
                "subslice_slice_lit_holding_local_bytes_escape.kova",
                """
fn leak() -> [][]u8 {
    let s = "abc"
    let xs: [][]u8 = [s.as_bytes()]
    return xs[0..1]
}
""",
            ),
            (
                "struct_field_assign_temp_bytes_escape.kova",
                """
import std.fmt.{Buf}
struct W { data: []u8 }
fn leak(b: Buf, p: []u8) -> W {
    let mut w = W { data: p }
    w.data = b.as_str().as_bytes()
    return w
}
""",
            ),
            (
                "struct_field_assign_local_vec_escape.kova",
                """
import std.collections.{Vec}
struct W { data: []i64 }
fn leak(p: []i64) -> W {
    let mut w = W { data: p }
    let mut v = Vec[i64].new()
    v.push(12345)
    w.data = v.as_slice()
    return w
}
""",
            ),
            (
                "array_elem_assign_temp_bytes_escape.kova",
                """
fn leak(p: []u8) -> [1][]u8 {
    let mut a: [1][]u8 = [p]
    a[0] = "abc".as_bytes()
    return a
}
""",
            ),
            (
                "struct_field_assign_mutate_owner.kova",
                """
struct W { data: []u8 }
fn bad() -> u8 {
    let mut s = "hello"
    let mut w = W { data: [] }
    w.data = s.as_bytes()
    s = "world"
    return w.data[0]
}
""",
            ),
            (
                "struct_second_field_assign_preserves_first_loan.kova",
                """
struct Pair { a: []u8, b: []u8 }
fn bad() -> u8 {
    let mut s1 = "hello"
    let s2 = "world"
    let mut p = Pair { a: s1.as_bytes(), b: [] }
    p.b = s2.as_bytes()
    s1 = "changed"
    return p.a[0]
}
""",
            ),
            (
                "closure_tail_expr_temp_bytes_escape.kova",
                """
import std.fmt.{Buf}
fn leak(b: Buf) -> []u8 {
    let f = || -> []u8 { b.as_str().as_bytes() }
    return f()
}
""",
            ),
            (
                "closure_tail_expr_local_vec_escape.kova",
                """
import std.collections.{Vec}
fn leak() -> []i64 {
    let f = || -> []i64 {
        let mut v = Vec[i64].new()
        v.push(123456)
        v.as_slice()
    }
    return f()
}
""",
            ),
            (
                "for_loop_temp_bytes_escape.kova",
                """
import std.fmt.{Buf}
fn leak(b: Buf) -> []u8 {
    for x in [b.as_str().as_bytes()] {
        return x
    }
    return []
}
""",
            ),
        )
        for name, src in cases:
            with self.subTest(case=name):
                self._assert_e0712(name, src)


if __name__ == "__main__":
    unittest.main()
