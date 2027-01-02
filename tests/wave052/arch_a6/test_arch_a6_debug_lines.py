#!/usr/bin/env python3
"""Arch-Perf Tier A6: AArch64 direct backend shared immutable debug line tables tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
EXE = ".exe" if os.name == "nt" else ""
DEFAULT_PREVIEW_KOVA = Path("/private/tmp/wt-kova-052/052-preview/build-052-preview/kova")


def _find_kova_bin() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin).resolve()
        if p.is_file():
            return p
    local_bin = ROOT / "build" / f"kova{EXE}"
    if local_bin.is_file():
        return local_bin
    if DEFAULT_PREVIEW_KOVA.is_file():
        return DEFAULT_PREVIEW_KOVA
    return None


RUNTIME_PROBE = """package main

import stage1.direct_aarch64.arm64_lower.{
    DebugLineCache, build_shared_debug_line_table_from_cbpir,
    build_shared_debug_line_table_from_paths, direct_aarch64_lower_raw,
    direct_aarch64_lower_raw_shared, resolve_debug_lines, resolve_debug_lines_shared,
    resolve_debug_lines_with_cache,
}
import stage1.direct_common.direct_obj.{ObjDebugLine, ObjUnit}
import stage1.direct_common.direct_types.{DirectLowerOptions, DirectTarget}
import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_NONE, CBPIR_OP_CONST, CBPIR_OP_RETURN,
    CBPIR_TY_I64, CBPIR_TY_VOID, CbpirBlock, CbpirFile, CbpirFuncDecl, CbpirInst,
    CbpirInternPool, CbpirPod, CbpirSpan, CbpirType,
}
import stage1.runtime_abi.{keel_remove_file}
import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}
import std.io.{eprintln}
import std.mem.{ArenaMgr}
import std.os.{env_get}
import std.task.native.{WorkerScope, native_workers, work_next}
import std.alloc.{Layout, SystemAllocator}

fn prim_type(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0, name_sym: CBPIR_NONE,
        pkg_fp_sym: CBPIR_NONE, first: CBPIR_NONE, second: CBPIR_NONE,
        extra_start: 0, extra_len: 0,
    }
}

fn bytes_equal(a: DomainBytes, b: DomainBytes) -> bool {
    if a.len() != b.len() { return false }
    for i in 0..a.len() {
        let ab = a.at(i) ?? { return false }
        let bb = b.at(i) ?? { return false }
        if ab != bb { return false }
    }
    return true
}

struct ParallelCtx {
    blob_addr: i64,
    blob_len: i64,
    debug_lines_addr: i64,
    ref0_addr: i64,
    ref0_len: i64,
    ref1_addr: i64,
    ref1_len: i64,
    ok_count: i64,
    fail_count: i64,
}

fn worker_entry(arg: *mut void) {
    let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
    let ctx_addr = scope.context + scope.index * builtin.size_of[ParallelCtx]()
    let mut ctx = unsafe { ptr_load[ParallelCtx](ctx_addr, 0) }
    let next = work_next()
    while true {
        let ticket = unsafe { next(scope.queue) }
        if ticket < 0 { break }
        let Some(arena) = ArenaMgr.try_unbounded() else {
            ctx.fail_count += 1
            break
        }
        let ok = with (mem: arena) {
            let shard = DomainVec[u32].new()
            defer shard.drop()
            let fid = ticket % 2
            shard.push(builtin.lossy_to[u32](fid))
            let ref_addr = if fid == 0 { ctx.ref0_addr } else { ctx.ref1_addr }
            let ref_len = if fid == 0 { ctx.ref0_len } else { ctx.ref1_len }
            match direct_aarch64_lower_raw_shared(ctx.blob_addr, ctx.blob_len, DirectLowerOptions {
                target: DirectTarget.MacOsArm64,
                source_name: "cgu.kova",
                emit_entry: false,
                export_only: false,
                shard_fns: Some(shard),
            }, ctx.debug_lines_addr) {
                Ok(obj) => {
                    defer obj.drop()
                    if obj.len() != ref_len {
                        false
                    } else {
                        let mut same = true
                        for i in 0..ref_len {
                            let rb = unsafe { ptr_load[u8](ref_addr, i) }
                            let ob = obj.at(i) ?? 0
                            if rb != ob {
                                same = false
                                break
                            }
                        }
                        same
                    }
                },
                Err(_) => false,
            }
        }
        arena.destroy()
        if ok { ctx.ok_count += 1 } else { ctx.fail_count += 1 }
    }
    unsafe { ptr_store[ParallelCtx](ctx_addr, 0, ctx) }
}

fn main() -> i64 {
    let lf_path = env_get("A6_LF_PATH") ?? ""
    let crlf_path = env_get("A6_CRLF_PATH") ?? ""
    let empty_path = env_get("A6_EMPTY_PATH") ?? ""
    let missing_path = env_get("A6_MISSING_PATH") ?? ""
    let comment_path = env_get("A6_COMMENT_PATH") ?? ""
    let unused_path = env_get("A6_UNUSED_PATH") ?? ""
    if lf_path == "" || crlf_path == "" || empty_path == "" || missing_path == "" || comment_path == "" || unused_path == "" {
        eprintln("missing env paths")
        return 1
    }

    // 1. Build shared table with duplicate entries inside a temporary arena and destroy the arena.
    let paths = DomainVec[String].new()
    defer paths.drop()
    paths.push(lf_path)
    paths.push(crlf_path)
    paths.push(lf_path) // duplicate must be deduplicated
    paths.push(empty_path)
    paths.push(missing_path)
    paths.push(comment_path)
    paths.push(crlf_path) // duplicate must be deduplicated

    let build_arena = ArenaMgr.unbounded()
    let mut built_ok = false
    let shared_opt = with (mem: build_arena) {
        match build_shared_debug_line_table_from_paths(paths) {
            Ok(owner) => {
                built_ok = true
                Some(owner)
            },
            Err(e) => {
                eprintln("build failed: " + e)
                None
            },
        }
    }
    build_arena.destroy()
    if !built_ok { return 2 }
    let Some(shared) = shared_opt else { return 2 }
    defer shared.drop()
    if shared.len() != 5 {
        eprintln("expected 5 deduplicated entries")
        return 3
    }

    // 2. Build empty table (0 files) and verify safe no-op lookup.
    let no_paths = DomainVec[String].new()
    defer no_paths.drop()
    let empty_shared = build_shared_debug_line_table_from_paths(no_paths) catch e {
        eprintln("empty build failed: " + e)
        return 4
    }
    defer empty_shared.drop()
    if empty_shared.len() != 0 {
        eprintln("expected 0 entries in empty table")
        return 5
    }

    // 3. Resolve identical units via uncached, DebugLineCache, and shared table.
    let u_uncached = ObjUnit.create() catch { return 6 }
    defer u_uncached.destroy()
    let u_cached = ObjUnit.create() catch { return 6 }
    defer u_cached.destroy()
    let u_shared = ObjUnit.create() catch { return 6 }
    defer u_shared.destroy()
    let u_empty = ObjUnit.create() catch { return 6 }
    defer u_empty.destroy()

    for fi in 0..5 {
        let fp = if fi == 0 { lf_path } else if fi == 1 { crlf_path } else if fi == 2 { empty_path } else if fi == 3 { missing_path } else { comment_path }
        u_uncached.debug_files.push(fp)
        u_cached.debug_files.push(fp)
        u_shared.debug_files.push(fp)
        u_empty.debug_files.push(fp)
    }
    // Include valid tokens, out-of-range tokens (-1, 99999), and out-of-range file indices (-1, 99).
    let toks = [0, 1, 2, 4, 8, 12, -1, 99999]
    let mut pc: i64 = 0
    for fi in 0..5 {
        for ti in 0..8 {
            let r = ObjDebugLine { pc: pc, file: fi, line: toks[ti] }
            u_uncached.debug_lines.push(r)
            u_cached.debug_lines.push(r)
            u_shared.debug_lines.push(r)
            u_empty.debug_lines.push(r)
            pc += 4
        }
    }
    let bad_f0 = ObjDebugLine { pc: pc, file: -1, line: 0 }
    let bad_f1 = ObjDebugLine { pc: pc + 4, file: 99, line: 0 }
    u_uncached.debug_lines.push(bad_f0); u_uncached.debug_lines.push(bad_f1)
    u_cached.debug_lines.push(bad_f0); u_cached.debug_lines.push(bad_f1)
    u_shared.debug_lines.push(bad_f0); u_shared.debug_lines.push(bad_f1)
    u_empty.debug_lines.push(bad_f0); u_empty.debug_lines.push(bad_f1)

    resolve_debug_lines(u_uncached)
    let mut cache = DebugLineCache.create()
    resolve_debug_lines_with_cache(u_cached, cache)

    // 4. Build CBPIR blob referencing lf_path & crlf_path (NOT unused_path!),
    // lower uncached reference objects BEFORE deleting files from disk.
    let pool = CbpirInternPool.create() catch { return 7 }
    defer pool.destroy()
    let t_void = pool.intern_type("void", prim_type(CBPIR_TY_VOID)) catch { return 7 }
    let t_i64 = pool.intern_type("i64", prim_type(CBPIR_TY_I64)) catch { return 7 }
    let c_val = pool.intern_const_scalar(42, CBPIR_CONST_INT, t_i64) catch { return 7 }
    let s_lf = pool.intern_sym(lf_path) catch { return 7 }
    let s_crlf = pool.intern_sym(crlf_path) catch { return 7 }
    let s_unused = pool.intern_sym(unused_path) catch { return 7 }
    pool.files.push(CbpirFile { path_sym: s_lf, flags: 0 })
    pool.files.push(CbpirFile { path_sym: s_crlf, flags: 0 })
    pool.files.push(CbpirFile { path_sym: s_unused, flags: 0 })

    for idx in 0..4 {
        let name = if idx == 0 { "a6_fn_0" } else if idx == 1 { "a6_fn_1" } else if idx == 2 { "a6_fn_2" } else { "a6_fn_3" }
        let sym = pool.intern_sym(name) catch { return 7 }
        let fid_u16: u16 = if (idx % 2) == 0 { 0 } else { 1 }
        let sp_start = builtin.truncate[u32](pool.spans.len())
        pool.spans.push(CbpirSpan { line: 0, col: 1, file_id: fid_u16 })
        pool.spans.push(CbpirSpan { line: 4, col: 1, file_id: fid_u16 })
        let istart = builtin.truncate[u32](pool.insts.len())
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64,
            op0: c_val, op1: 0, op2: 0, span_id: 0, scope_id: CBPIR_NONE,
        })
        pool.insts.push(CbpirInst {
            opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
            op0: 0, op1: 0, op2: 0, span_id: 1, scope_id: CBPIR_NONE,
        })
        let bi = pool.push_extra(0) catch { return 7 }
        let _ = pool.push_extra(1) catch { return 7 }
        let bs = builtin.truncate[u32](pool.blocks.len())
        pool.blocks.push(CbpirBlock {
            insts_start: bi, insts_len: 2, tail_inst: CBPIR_NONE,
            cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
        })
        let fn_id = builtin.truncate[u32](pool.funcs.len())
        let pod_id = builtin.truncate[u32](pool.pods.len())
        pool.funcs.push(CbpirFuncDecl {
            name_sym: sym, link_sym: sym, export_sym: CBPIR_NONE, ret_type: t_i64,
            params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
            flags: 0, pod_index: pod_id, effect_mask: 0,
        })
        pool.pods.push(CbpirPod {
            fn_id: fn_id, blocks_start: bs, blocks_len: 1,
            insts_start: istart, insts_len: 2,
            spans_start: sp_start, spans_len: 2, scopes_start: 0, scopes_len: 0,
            decl_span_id: 0, entry_block: 0, reserved: 0,
        })
    }

    let blob = pool.serialize(0, CBPIR_NONE, CBPIR_NONE, false) catch e {
        eprintln("serialize failed: " + e)
        return 8
    }
    defer blob.drop()
    let baddr = unsafe { builtin.lossy_to[i64](builtin.addr(blob.as_mut_ptr())) }

    // Reference uncached Mach-O objects per shard while files still exist on disk.
    let s0 = DomainVec[u32].new(); defer s0.drop(); s0.push(0)
    let s1 = DomainVec[u32].new(); defer s1.drop(); s1.push(1)
    let ref0 = direct_aarch64_lower_raw(baddr, blob.len(), DirectLowerOptions {
        target: DirectTarget.MacOsArm64, source_name: "cgu.kova",
        emit_entry: false, export_only: false, shard_fns: Some(s0),
    }) catch e { eprintln("ref0 failed: " + e.message()); return 9 }
    defer ref0.drop()
    let ref1 = direct_aarch64_lower_raw(baddr, blob.len(), DirectLowerOptions {
        target: DirectTarget.MacOsArm64, source_name: "cgu.kova",
        emit_entry: false, export_only: false, shard_fns: Some(s1),
    }) catch e { eprintln("ref1 failed: " + e.message()); return 9 }
    defer ref1.drop()

    // Build shared table from CBPIR: must include ONLY lf_path & crlf_path (2 entries, NOT unused_path!).
    let cbpir_shared = build_shared_debug_line_table_from_cbpir(baddr, blob.len(), "cgu.kova") catch e {
        eprintln("cbpir shared build failed: " + e)
        return 10
    }
    defer cbpir_shared.drop()
    if cbpir_shared.len() != 2 {
        eprintln("expected 2 used files in cbpir shared table")
        return 11
    }

    // DELETE ALL SOURCE FILES FROM DISK!
    // Any repeated file read during resolution or parallel shard lowering would immediately fail parity!
    unsafe {
        keel_remove_file(lf_path)
        keel_remove_file(crlf_path)
        keel_remove_file(empty_path)
        keel_remove_file(comment_path)
        keel_remove_file(unused_path)
    }

    // Resolve shared unit inside two distinct destroyed arenas after source deletion.
    let a1 = ArenaMgr.unbounded()
    with (mem: a1) { resolve_debug_lines_shared(u_shared, shared.ptr_addr()) }
    a1.destroy()
    let a2 = ArenaMgr.unbounded()
    with (mem: a2) { resolve_debug_lines_shared(u_empty, empty_shared.ptr_addr()) }
    a2.destroy()

    // Exact row-by-row parity check (uncached == cached == shared).
    for i in 0..u_uncached.debug_lines.len() {
        let r0 = u_uncached.debug_lines.index_get(i)
        let r1 = u_cached.debug_lines.index_get(i)
        let r2 = u_shared.debug_lines.index_get(i)
        if r0.pc != r1.pc || r0.file != r1.file || r0.line != r1.line {
            eprintln("cached mismatch")
            return 12
        }
        if r0.pc != r2.pc || r0.file != r2.file || r0.line != r2.line {
            eprintln("shared mismatch")
            return 13
        }
    }

    // Verify LF & CRLF files resolved real positive line numbers (> 1 on later tokens).
    if u_shared.debug_lines.index_get(4).line <= 1 || u_shared.debug_lines.index_get(8 + 4).line <= 1 {
        eprintln("expected resolved line numbers > 1 for LF and CRLF")
        return 14
    }

    // Verify empty table left original token indices untouched (no disk read, no crash).
    if u_empty.debug_lines.index_get(4).line != 8 {
        eprintln("empty shared table unexpectedly altered line")
        return 15
    }

    // Verify byte-identical Mach-O output using cbpir_shared AFTER files were deleted!
    let got0 = direct_aarch64_lower_raw_shared(baddr, blob.len(), DirectLowerOptions {
        target: DirectTarget.MacOsArm64, source_name: "cgu.kova",
        emit_entry: false, export_only: false, shard_fns: Some(s0),
    }, cbpir_shared.ptr_addr()) catch e { eprintln("got0 failed: " + e.message()); return 16 }
    defer got0.drop()
    let got1 = direct_aarch64_lower_raw_shared(baddr, blob.len(), DirectLowerOptions {
        target: DirectTarget.MacOsArm64, source_name: "cgu.kova",
        emit_entry: false, export_only: false, shard_fns: Some(s1),
    }, cbpir_shared.ptr_addr()) catch e { eprintln("got1 failed: " + e.message()); return 16 }
    defer got1.drop()
    if !bytes_equal(ref0, got0) || !bytes_equal(ref1, got1) {
        eprintln("Mach-O byte mismatch between uncached and shared")
        return 17
    }

    // Verify parallel cross-shard read-only safety across 4 worker threads & 8 tasks.
    let workers: i64 = 4
    let tasks: i64 = 8
    let mut alloc = SystemAllocator.create()
    let stride = builtin.size_of[ParallelCtx]()
    let lay = Layout { size: stride * workers, align: builtin.align_of[ParallelCtx]() }
    let rows = alloc.alloc(lay) catch { return 18 }
    defer alloc.free(rows, lay)
    let ref0_ptr = unsafe { builtin.lossy_to[i64](builtin.addr(ref0.as_mut_ptr())) }
    let ref1_ptr = unsafe { builtin.lossy_to[i64](builtin.addr(ref1.as_mut_ptr())) }
    for w in 0..workers {
        unsafe {
            ptr_store[ParallelCtx](rows + w * stride, 0, ParallelCtx {
                blob_addr: baddr,
                blob_len: blob.len(),
                debug_lines_addr: cbpir_shared.ptr_addr(),
                ref0_addr: ref0_ptr,
                ref0_len: ref0.len(),
                ref1_addr: ref1_ptr,
                ref1_len: ref1.len(),
                ok_count: 0,
                fail_count: 0,
            })
        }
    }
    let entry: extern "C" fn(*mut void) -> void = |arg: *mut void| { worker_entry(arg) }
    let run = native_workers()
    if !unsafe { run(tasks, workers, rows, entry) } {
        eprintln("native_workers failed")
        return 19
    }
    let mut total_ok: i64 = 0
    let mut total_fail: i64 = 0
    for w in 0..workers {
        let ctx = unsafe { ptr_load[ParallelCtx](rows + w * stride, 0) }
        total_ok += ctx.ok_count
        total_fail += ctx.fail_count
    }
    if total_fail != 0 || total_ok != tasks {
        eprintln("parallel byte-parity check failed")
        return 20
    }
    return 0
}
"""


class ArchA6SharedDebugLinesTests(unittest.TestCase):
    def test_cpp_loc_report(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/check_cpp_loc_guard.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIsInstance(report["cpp_loc"], int)
        self.assertGreater(report["cpp_loc"], 0)

    def test_stage1_boundary_audit_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/audit_stage1_boundaries.py")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Stage-1 boundary audit: PASS", proc.stdout)

    def test_query_fingerprints_untouched(self) -> None:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "HEAD", "--", "compiler/query_fingerprints.kova"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "")

    def test_shared_table_owner_contract_and_read_only_lookup(self) -> None:
        src = (ROOT / "compiler/direct_aarch64/arm64_lower.kova").read_text(encoding="utf-8")
        for needle in (
            "pub const SHARED_DEBUG_LINE_TABLE_VERSION: u32 = 1",
            "@repr(.c)\npub struct SharedDebugLineEntry",
            "@repr(.c)\npub struct SharedDebugLineTable",
            "pub struct SharedDebugLineTableOwner",
            "SystemAllocator.create()",
            "pub fn build_shared_debug_line_table_from_paths(",
            "pub fn build_shared_debug_line_table_from_cbpir(",
            "pub fn resolve_debug_lines_shared(",
            "pub fn direct_aarch64_lower_raw_shared(",
            "pub fn arm64_object_bytes_shared(",
        ):
            self.assertIn(needle, src)

        # Ensure resolve_debug_lines_shared's debug_lines_addr != 0 branch NEVER reads files or lexes.
        fn_m = re.search(r"pub fn resolve_debug_lines_shared\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(fn_m)
        body = fn_m.group(0)
        branch_m = re.search(r"if debug_lines_addr != 0 \{", body)
        self.assertIsNotNone(branch_m)
        brace_start = branch_m.end() - 1
        depth = 0
        brace_end = -1
        for i in range(brace_start, len(body)):
            ch = body[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    brace_end = i
                    break
        self.assertGreater(brace_end, brace_start)
        shared_branch = body[brace_start + 1 : brace_end]
        tail = body[brace_end + 1 :].lstrip()
        self.assertTrue(tail.startswith("else"), f"expected else branch after shared lookup, got: {tail[:40]!r}")
        self.assertIn("shared_table_find(debug_lines_addr, path)", shared_branch)
        self.assertNotIn("keel_read_file", shared_branch)
        self.assertNotIn("lex_syntax_source", shared_branch)

        # Legacy entrypoints fall back cleanly with debug_lines_addr == 0.
        self.assertIn("pub fn resolve_debug_lines_with_cache(unit: ObjUnit, mut cache: DebugLineCache)", src)
        self.assertIn("arm64_object_bytes_shared(blob_addr, blob_len, opts, false, 0)", src)

    def test_cross_shard_lifecycle_and_drop_after_join(self) -> None:
        src = (ROOT / "compiler/llvm_lower_cgu.kova").read_text(encoding="utf-8")

        job_m = re.search(r"struct LilShardJob \{(.*?)\n\}", src, re.DOTALL)
        self.assertIsNotNone(job_m)
        self.assertIn("debug_lines_addr: i64", job_m.group(1))

        dyn_m = re.search(r"fn lil_link_shards_dynamic\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(dyn_m)
        dyn_body = dyn_m.group(0)
        self.assertEqual(dyn_body.count("direct_build_shared_debug_lines("), 1)
        build_pos = dyn_body.index("direct_build_shared_debug_lines(")
        compile_pos = dyn_body.index("lil_compile_misses(")
        defer_pos = dyn_body.index("dl.drop()")
        self.assertLess(dyn_body.index("missed.len() > 0"), build_pos)
        self.assertLess(build_pos, compile_pos)
        self.assertIn("defer {", dyn_body)
        self.assertLess(defer_pos, compile_pos)
        self.assertIn("direct_is_macos_arm64(target.triple)", dyn_body)
        self.assertIn("direct_aarch64_debug_enabled()", dyn_body)

        # Sequential fallback and parallel worker both forward debug_lines_addr.
        misses_m = re.search(r"fn lil_compile_misses\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(misses_m)
        misses_body = misses_m.group(0)
        self.assertIn("debug_lines_addr: debug_lines_addr", misses_body)
        self.assertIn("lil_compile_shard(backend, blob_addr, blob_len, work, kind, target, legacy_spawn, analysis_addr, debug_lines_addr)", misses_body)

        run_m = re.search(r"fn lil_run_shards\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(run_m)
        self.assertIn("job.debug_lines_addr", run_m.group(0))

        # Preserve single lil_try_direct invocation invariant.
        emit_m = re.search(r"pub fn lil_emit_pir_object\(.*?\n\}", src, re.DOTALL)
        shard_m = re.search(r"fn lil_compile_shard\(.*?\n\}", src, re.DOTALL)
        self.assertIsNotNone(emit_m)
        self.assertIsNotNone(shard_m)
        self.assertEqual(emit_m.group(0).count("lil_try_direct("), 1)
        self.assertEqual(shard_m.group(0).count("lil_try_direct("), 1)

    def test_runtime_parity_edge_cases_and_zero_reread_across_shards(self) -> None:
        kova_bin = _find_kova_bin()
        if kova_bin is None:
            self.skipTest("no kova binary available")

        with tempfile.TemporaryDirectory(prefix="kova-a6-debug-") as td:
            work = Path(td).resolve()
            lf_file = work / "lf.kova"
            crlf_file = work / "crlf.kova"
            empty_file = work / "empty.kova"
            comment_file = work / "comment.kova"
            unused_file = work / "unused.kova"
            missing_file = work / "does_not_exist.kova"

            lf_file.write_bytes(b"fn alpha() -> i64 {\n    let x = 1\n    return x\n}\n")
            crlf_file.write_bytes(b"fn beta() -> i64 {\r\n    let y = 2\r\n    return y\r\n}\r\n")
            empty_file.write_bytes(b"")
            comment_file.write_bytes(b"// comment only\n   \n/* block */\n")
            unused_file.write_bytes(b"fn never_used() -> i64 { return 0 }\n")

            probe_src = work / "probe.kova"
            probe_bin = work / f"probe{EXE}"
            probe_src.write_text(RUNTIME_PROBE, encoding="utf-8")

            env = dict(
                os.environ,
                KOVA_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
                KOVA_NO_CACHE="1",
            )
            build = subprocess.run(
                [str(kova_bin), "build", str(probe_src), "-O0", "-o", str(probe_bin)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"probe build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
            )

            run_env = dict(
                env,
                A6_LF_PATH=str(lf_file),
                A6_CRLF_PATH=str(crlf_file),
                A6_EMPTY_PATH=str(empty_file),
                A6_MISSING_PATH=str(missing_file),
                A6_COMMENT_PATH=str(comment_file),
                A6_UNUSED_PATH=str(unused_file),
            )
            run = subprocess.run(
                [str(probe_bin)],
                cwd=ROOT,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(
                run.returncode,
                0,
                f"probe run failed (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
