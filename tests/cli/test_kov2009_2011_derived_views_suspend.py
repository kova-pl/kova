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

    def run_kova(self, *args, cwd=ROOT, expected_rc=0, timeout=240, use_cache=False):
        env = dict(self.env)
        if use_cache:
            env["KOVA_NO_CACHE"] = "0"
            env["KEEL_NO_CACHE"] = "0"
        res = subprocess.run(
            [str(self.kova), *map(str, args)],
            cwd=cwd,
            env=env,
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

pub fn first_cursor_header(a: RowCursor, b: RowCursor) -> Option[HeaderView] {
    let _ = b.current_opt()
    return a.current_opt()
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
import pkg_b.{extract_payload_result, first_cursor_header, opt_header_view, drop_cursor}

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

    // 4. Cross-package two-cursor single-source return: mutating unborrowed cursor `c2` is legal!
    let mut c2 = RowCursor.new()
    c2.push_byte(7)
    c2.push_byte(8)
    let mut first_byte_only: i64 = 0
    match first_cursor_header(c, c2) {
        Some(hdr) => {
            c2.grow_and_reallocate()
            first_byte_only = builtin.to[i64](hdr.payload[0])
        },
        None => assert(false),
    }
    assert_eq(first_byte_only, 10)
    let _ = drop_cursor(move c2)
    let _ = drop_cursor(move c)

    println("KOV2009_XPKG_OK")
    return 0
}
""", encoding="utf-8")

            bmeta_a = self.run_kova("check", pkg_a, "--emit-bmeta", cwd=ws)
            doc_a = json.loads(bmeta_a.stdout)
            self.assertIn("summary", doc_a)
            self.assertEqual(doc_a["summary"]["wire"]["package"], "pkg_a")
            self.assertEqual(len(doc_a["summary"]["bmeta_layers"]["l3_entry_abi"]), 64)
            self.assertNotIn("_buf", doc_a.get("declarations", ""))

            bmeta_b = self.run_kova("check", pkg_b, "--emit-bmeta", cwd=ws)
            doc_b = json.loads(bmeta_b.stdout)
            self.assertIn("summary", doc_b)
            self.assertEqual(doc_b["summary"]["wire"]["package"], "pkg_b")
            pkg_b_abi_digest = doc_b["summary"]["bmeta_layers"]["l3_entry_abi"]
            self.assertEqual(len(pkg_b_abi_digest), 64)

            # Consumer loads & verifies a KBM3 bmeta artifact incorporating pkg_b's
            # emitted l3_entry_abi digest + v5 projection summaries for `opt_header_view`
            # and two-cursor `first_cursor_header` (R1 #8).
            v5_consumer = ws / "v5_consumer_verify.kova"
            v5_consumer.write_text(f"""\
package v5_consumer_verify
import stage1.runtime_abi.{{str_at, str_slice}}
import stage1.storage.vec.{{DomainVec}}
import stage1.build_dag.{{build_bmeta_decode, build_bmeta_encode, build_bmeta_parse_json}}
import stage1.build_dag_json.{{build_quote}}
import stage1.hir_facts.borrow_views.{{
    BV_ERR_LEGACY_OR_UNKNOWN_SUMMARY, BV_ERR_POST_OWNER_MUTATION,
    BV_PERM_SHARED, BV_SRC_PARAM_BORROWED, BV_VARIANT_SOME,
    HirCrossPkgCallProof, HirViewDescriptor, bv_verify_cross_pkg_derived_view,
}}
import stage1.hir_facts.fact_contract.{{
    FACT_EXIT_DROP_NORMAL, FACT_INV_ON_OWNER_DROP, FACT_INV_ON_OWNER_MOVE,
    FACT_INV_ON_OWNER_WRITE, FACT_PARAM_ROLE_BORROW_SHARED,
    FACT_PRECOND_LIVE_INPUT, FACT_RET_ORIGIN_PARAM_BORROW,
    HirCaptureEnvFact, HirFunctionFacts, HirItemProjectionSummary,
    HirValueFacts, StableItemIdentity,
}}
import stage1.hir_facts.fact_wire.{{
    bmeta_close_facts, bmeta_decode_fact_section,
    bmeta_encode_v5_function_facts, bmeta_encode_v5_projection_summary,
    bmeta_encode_v5_section, bmeta_encode_v5_value_facts, bmeta_fact_decl_key,
}}

fn decl_sig(record: String) -> String {{
    let key = bmeta_fact_decl_key(record, "fn") catch {{ assert(false); "" }}
    let mut nl = 0
    let mut start = 0
    for i in 0..key.len() {{
        if str_at(key, i) == 10 {{ nl += 1; if nl == 2 {{ start = i + 1; break }} }}
    }}
    return str_slice(key, start, key.len())
}}

fn main() -> i64 {{
    let target = "x86_64-pc-windows-msvc 8 little"
    let fn_first = "{{\\"name\\":\\"first_cursor_header\\",\\"params\\":[\\"pkg_a.RowCursor\\",\\"pkg_a.RowCursor\\"],\\"ret\\":\\"Option[pkg_a.HeaderView]\\"}}"
    let fn_opt = "{{\\"name\\":\\"opt_header_view\\",\\"params\\":[\\"pkg_a.RowCursor\\"],\\"ret\\":\\"Option[pkg_a.HeaderView]\\"}}"
    let sig_first = decl_sig(fn_first)
    let sig_opt = decl_sig(fn_opt)
    let inv = FACT_INV_ON_OWNER_MOVE | FACT_INV_ON_OWNER_WRITE | FACT_INV_ON_OWNER_DROP
    let roles_1 = DomainVec[i64].new()
    defer roles_1.drop()
    roles_1.push(FACT_PARAM_ROLE_BORROW_SHARED)
    let roles_2 = DomainVec[i64].new()
    defer roles_2.drop()
    roles_2.push(FACT_PARAM_ROLE_BORROW_SHARED)
    roles_2.push(FACT_PARAM_ROLE_BORROW_SHARED)
    let caps = DomainVec[HirCaptureEnvFact].new()
    defer caps.drop()
    let proj = HirItemProjectionSummary {{
        defining_package: "pkg_a",
        defining_symbol: "RowCursor.current_opt",
        return_origin_kind: FACT_RET_ORIGIN_PARAM_BORROW,
        return_source_param: Some(0),
        return_public_path: "payload",
        return_invalidation_mask: Some(inv),
        captures_known: true,
        precondition_mask: Some(FACT_PRECOND_LIVE_INPUT),
        handoff_mask: Some(0),
        exit_drop_mask: Some(FACT_EXIT_DROP_NORMAL),
        unknown_flags: 0,
    }}
    let vf = bmeta_encode_v5_value_facts(HirValueFacts {{}})
    let row_first = "[\\"fn\\",\\"first_cursor_header\\"," + build_quote(sig_first) + ",[" + vf + "," + vf + "," + vf + "]," +
        bmeta_encode_v5_function_facts(HirFunctionFacts {{}}) + "," +
        bmeta_encode_v5_projection_summary(proj, roles_2, caps) + "]"
    let row_opt = "[\\"fn\\",\\"opt_header_view\\"," + build_quote(sig_opt) + ",[" + vf + "," + vf + "]," +
        bmeta_encode_v5_function_facts(HirFunctionFacts {{}}) + "," +
        bmeta_encode_v5_projection_summary(proj, roles_1, caps) + "]"
    let summary = "{{\\"package\\":\\"pkg_b\\",\\"bmeta_layers\\":{{\\"abi\\":\\"l3_abi_v3\\",\\"l3_entry_abi\\":" +
        build_quote({json.dumps(pkg_b_abi_digest)}) + "}},\\"fns\\":[" + fn_first + "," + fn_opt +
        "],\\"methods\\":[],\\"structs\\":[],\\"enums\\":[],\\"semantic_facts\\":" +
        bmeta_encode_v5_section("pkg_b", target, "[" + row_first + "," + row_opt + "]") + "}}"
    let parsed = build_bmeta_parse_json("{{\\"version\\":3,\\"summary\\":" + summary + "}}") catch err {{ assert_msg(false, err); return 1 }}
    let kbm3 = build_bmeta_encode(parsed) catch err {{ assert_msg(false, err); return 1 }}
    defer kbm3.drop()
    let restored = build_bmeta_decode(kbm3) catch err {{ assert_msg(false, err); return 1 }}
    assert(restored.payload != "")
    let Some(move facts) = (bmeta_decode_fact_section(summary, "pkg_b", true) catch err {{ assert_msg(false, err); return 1 }}) else {{ assert(false); return 1 }}
    let id_opt = StableItemIdentity {{
        package_path: "pkg_b", item_kind: "fn", canonical_name: "opt_header_view",
        signature_digest_hex: sig_opt, ir_schema_version: 5,
    }}
    let id_first = StableItemIdentity {{
        package_path: "pkg_b", item_kind: "fn", canonical_name: "first_cursor_header",
        signature_digest_hex: sig_first, ir_schema_version: 5,
    }}
    let arg_v = HirViewDescriptor {{
        view_id: 1, source_id: 10, source_kind: BV_SRC_PARAM_BORROWED,
        perm: BV_PERM_SHARED, range_lo: 0, range_hi: 16, generation: 1,
        invalidation_mask: inv,
    }}
    let proof1 = HirCrossPkgCallProof {{ live_arg_mask: 1 }}
    let (ok_r, derived) = bv_verify_cross_pkg_derived_view(
        facts, id_opt, target, "pkg_a", "RowCursor.current_opt",
        arg_v, 0, 2, BV_VARIANT_SOME, BV_VARIANT_SOME, true, false, false, 1, proof1, false, 2)
    assert(ok_r.ok && derived.defining_pkg == "pkg_a" && derived.field_path == "payload")
    let (bad_grow, _) = bv_verify_cross_pkg_derived_view(
        facts, id_opt, target, "pkg_a", "RowCursor.current_opt",
        arg_v, 0, 2, BV_VARIANT_SOME, BV_VARIANT_SOME, true, false, true, 1, proof1, false, 3)
    assert_eq(bad_grow.error_code, BV_ERR_POST_OWNER_MUTATION)
    // Two-cursor summary requires live_arg_mask covering BOTH params (mask=3) and ties return to param 0!
    let proof2_ok = HirCrossPkgCallProof {{ live_arg_mask: 3 }}
    let (ok_first, derived2) = bv_verify_cross_pkg_derived_view(
        facts, id_first, target, "pkg_a", "RowCursor.current_opt",
        arg_v, 0, 2, BV_VARIANT_SOME, BV_VARIANT_SOME, true, false, false, 1, proof2_ok, false, 4)
    assert(ok_first.ok && derived2.defining_pkg == "pkg_a")
    let proof2_missing_second = HirCrossPkgCallProof {{ live_arg_mask: 1 }}
    let (bad_proof2, _) = bv_verify_cross_pkg_derived_view(
        facts, id_first, target, "pkg_a", "RowCursor.current_opt",
        arg_v, 0, 2, BV_VARIANT_SOME, BV_VARIANT_SOME, true, false, false, 1, proof2_missing_second, false, 5)
    assert_eq(bad_proof2.error_code, BV_ERR_LEGACY_OR_UNKNOWN_SUMMARY)
    bmeta_close_facts(move facts)
    println("V5_BMETA_CONSUMER_OK")
    return 0
}}
""", encoding="utf-8")
            v5_res = self.run_kova("run", "--opt=0", v5_consumer, cwd=ROOT, timeout=600, use_cache=True)
            self.assertIn("V5_BMETA_CONSUMER_OK", v5_res.stdout)
            v5_consumer.unlink()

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
            (
                "r1_11_local_non_extern_keel_vthread_join_not_suspending.kova",
                """\
fn keel_vthread_join() -> i64 { return 1 }
fn ok() -> u8 {
    let s = "hello-local-fn"
    let v = s.as_bytes()
    let _ = keel_vthread_join()
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_2_all_branches_known_non_suspending_closure_ok.kova",
                """\
fn ok(cond: bool) -> u8 {
    let mut f: fn() -> void = || {}
    if cond { f = || {} }
    let s = "hello-resolved"
    let v = s.as_bytes()
    f()
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_3_mut_slice_param_only_used_before_yield_ok.kova",
                """\
extern "C" fn keel_coro_yield()
fn ok(a: []mut u8) -> u8 {
    a[0] = 7
    let b = a[0]
    unsafe { keel_coro_yield() }
    return b
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_4_captured_view_closure_only_used_before_yield_ok.kova",
                """\
extern "C" fn keel_coro_yield()
fn ok() -> u8 {
    let s = "hello-cap-ok"
    let v = s.as_bytes()
    let c = || -> u8 { return v[0] }
    let b = c()
    unsafe { keel_coro_yield() }
    return b
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_5_wait_evaluated_before_view_arg_ok.kova",
                """\
extern "C" fn keel_coro_yield()
fn wait() -> i64 {
    unsafe { keel_coro_yield() }
    return 1
}
fn consume(n: i64, view: []u8) -> u8 {
    let _ = n
    return view[0]
}
fn ok() -> u8 {
    let s = "hello-order-ok"
    return consume(wait(), s.as_bytes())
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
                "r1_1_short_view_across_select_wait.kova",
                "E0912",
                """\
fn bad() -> u8 {
    let s = "hello-select"
    let v = s.as_bytes()
    let _ = select { tick_ns(0) => 0 }
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_2_partial_indirect_call_unknown_param_and_closure.kova",
                "E0912",
                """\
fn bad(cb: fn() -> void, cond: bool) -> u8 {
    let mut f: fn() -> void = cb
    if cond { f = || {} }
    let s = "hello-partial"
    let v = s.as_bytes()
    f()
    return v[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_3_mut_slice_param_across_yield.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn bad(a: []mut u8) -> u8 {
    unsafe { keel_coro_yield() }
    a[0] = 7
    return a[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_3_mut_slice_struct_param_across_yield.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
struct MutWin { buf: []mut u8 }
fn bad(w: MutWin) -> u8 {
    unsafe { keel_coro_yield() }
    w.buf[0] = 9
    return w.buf[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_3_mut_slice_param_across_opaque_cb.kova",
                "E0912",
                """\
fn bad(a: []mut u8, cb: fn() -> void) -> u8 {
    cb()
    a[0] = 7
    return a[0]
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_3_generic_mut_slice_param_across_direct_yield.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn bad[T](a: []mut T, v: T) -> void {
    unsafe { keel_coro_yield() }
    a[0] = v
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_4_captured_short_view_closure_across_yield.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn bad() -> u8 {
    let s = "hello-cap"
    let v = s.as_bytes()
    let c = || -> u8 { return v[0] }
    unsafe { keel_coro_yield() }
    return c()
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_5_consume_view_before_suspending_arg.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn wait() -> i64 {
    unsafe { keel_coro_yield() }
    return 1
}
fn consume(view: []u8, n: i64) -> u8 {
    let _ = n
    return view[0]
}
fn bad() -> u8 {
    let s = "hello-arg"
    let v = s.as_bytes()
    return consume(v, wait())
}
fn main() -> i64 { return 0 }
""",
            ),
            (
                "r1_5_consume_inline_view_expr_before_suspending_arg.kova",
                "E0912",
                """\
extern "C" fn keel_coro_yield()
fn wait() -> i64 {
    unsafe { keel_coro_yield() }
    return 1
}
fn consume(view: []u8, n: i64) -> u8 {
    let _ = n
    return view[0]
}
fn bad() -> u8 {
    let s = "hello-inline-arg"
    return consume(s.as_bytes(), wait())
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
