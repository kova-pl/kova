"""Regression and complexity tests for lazy per-pod sparse VALUE indexing in cbpir_verify (PR-03)."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


KOVA_HARNESS = r'''
import stage1.pir.cbpir_format.{
    CBPIR_NONE, CBPIR_OP_EXPR_STMT, CBPIR_OP_NOP, CBPIR_XTAG_VALUE,
    CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod,
    cbpir_read_extra_u32, cbpir_read_inst, cbpir_read_pod, cbpir_read_section_dir,
}
import stage1.pir.cbpir_verify.{
    cbpir_verify_detailed, cbpir_verify_detailed_with_value_index_stats,
}
import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}
import std.fmt.{fmt_i64}

fn u32_of(v: i64) -> u32 {
    return builtin.truncate[u32](builtin.bitcast[u64](v))
}

fn i64_of(v: u32) -> i64 {
    return builtin.to[i64](v)
}

fn u64_to_i64(v: u64) -> i64 {
    return builtin.bitcast[i64](v)
}

fn make_nop(result_id: u32) -> CbpirInst {
    return CbpirInst {
        opcode: CBPIR_OP_NOP,
        flags: 0,
        result_id: result_id,
        type_id: CBPIR_NONE,
        op0: 0,
        op1: 0,
        op2: 0,
        span_id: CBPIR_NONE,
        scope_id: CBPIR_NONE,
    }
}

fn push_expr_stmt(pool: CbpirInternPool, vals: DomainVec[u32]) -> Result[void, String] {
    let start = u32_of(pool.extra_u32.len())
    let mut i: i64 = 0
    while i < vals.len() {
        let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
        let _ = pool.push_extra(vals.index_get(i))?
        i += 1
    }
    let len = u32_of(vals.len() * 2)
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_EXPR_STMT,
        flags: 0,
        result_id: CBPIR_NONE,
        type_id: CBPIR_NONE,
        op0: start,
        op1: len,
        op2: 0,
        span_id: CBPIR_NONE,
        scope_id: CBPIR_NONE,
    })
    return Ok(void)
}

fn push_expr_stmt_one(pool: CbpirInternPool, val_id: u32) -> Result[void, String] {
    let vals = DomainVec[u32].with_capacity(1)
    defer vals.drop()
    vals.push(val_id)
    return push_expr_stmt(pool, vals)
}

fn push_pod_record(pool: CbpirInternPool, name: String, insts_start: u32, insts_len: u32) -> Result[void, String] {
    let fn_sym = pool.intern_sym(name)?
    let fn_id = u32_of(pool.funcs.len())
    let pod_id = u32_of(pool.pods.len())
    pool.funcs.push(CbpirFuncDecl {
        name_sym: fn_sym,
        link_sym: fn_sym,
        export_sym: CBPIR_NONE,
        ret_type: CBPIR_NONE,
        params_start: 0,
        params_len: 0,
        decl_span: CBPIR_NONE,
        tls_dtor_fn: CBPIR_NONE,
        flags: 0,
        pod_index: pod_id,
        effect_mask: 0,
    })
    let blocks_start = u32_of(pool.blocks.len())
    pool.blocks.push(CbpirBlock {
        insts_start: 0,
        insts_len: 0,
        tail_inst: CBPIR_NONE,
        cleanups_start: 0,
        cleanups_len: 0,
        flags: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: fn_id,
        blocks_start: blocks_start,
        blocks_len: 1,
        insts_start: insts_start,
        insts_len: insts_len,
        spans_start: 0,
        spans_len: 0,
        scopes_start: 0,
        scopes_len: 0,
        decl_span_id: CBPIR_NONE,
        entry_block: 0,
        reserved: 0,
    })
    return Ok(void)
}

// Reference legacy linear-scan oracle mirroring pre-PR-03 behavior for parity verification.
fn legacy_pod_has_value_id(blob: DomainBytes, p_insts_start: i64, p_insts_len: i64, ins_count: i64, val_id: u32) -> bool {
    if val_id == CBPIR_NONE { return false }
    if i64_of(val_id) < p_insts_len { return true }
    let mut k: i64 = 0
    while k < p_insts_len {
        let idx = p_insts_start + k
        if idx < 0 || idx >= ins_count { return false }
        let ins = cbpir_read_inst(blob, u32_of(idx)) catch { return false }
        if ins.result_id == val_id { return true }
        k += 1
    }
    return false
}

fn legacy_collect_pod_errors(blob: DomainBytes) -> Result[DomainVec[String], String] {
    let errs = DomainVec[String].with_capacity(8)
    let pod_dir = cbpir_read_section_dir(blob, 7)?
    let ins_dir = cbpir_read_section_dir(blob, 9)?
    let ext_dir = cbpir_read_section_dir(blob, 10)?
    let pod_count = u64_to_i64(pod_dir.count)
    let ins_count = u64_to_i64(ins_dir.count)
    let ext_count = u64_to_i64(ext_dir.count)

    let mut pi: i64 = 0
    while pi < pod_count {
        let pod = cbpir_read_pod(blob, u32_of(pi)) catch err {
            errs.push(err)
            pi += 1
            continue
        }
        let p_insts_start = i64_of(pod.insts_start)
        let p_insts_len = i64_of(pod.insts_len)
        let mut ii: i64 = 0
        while ii < p_insts_len {
            let ins = cbpir_read_inst(blob, u32_of(p_insts_start + ii)) catch err {
                errs.push(err)
                ii += 1
                continue
            }
            if ins.opcode == CBPIR_OP_EXPR_STMT {
                let es = i64_of(ins.op0)
                let el = i64_of(ins.op1)
                if el == 0 {
                    errs.push("cbpir_verify: EXPR_STMT requires non-empty tagged args")
                } else if es + el > ext_count {
                    errs.push("cbpir_verify: EXPR_STMT tagged args out of ExtraU32Tab bounds")
                } else {
                    let mut pos: i64 = 0
                    let mut saw_value = false
                    while pos < el {
                        let tag = cbpir_read_extra_u32(blob, u32_of(es + pos)) catch err {
                            errs.push(err)
                            pos = el
                            continue
                        }
                        if pos + 2 > el {
                            errs.push("cbpir_verify: EXPR_STMT truncated tagged arg")
                            break
                        }
                        let payload = cbpir_read_extra_u32(blob, u32_of(es + pos + 1)) catch err {
                            errs.push(err)
                            pos = el
                            continue
                        }
                        if tag == CBPIR_XTAG_VALUE {
                            saw_value = true
                            if !legacy_pod_has_value_id(blob, p_insts_start, p_insts_len, ins_count, payload) {
                                errs.push("cbpir_verify: EXPR_STMT VALUE operand out of pod inst range")
                            }
                        }
                        pos += 2
                    }
                    if !saw_value {
                        errs.push("cbpir_verify: EXPR_STMT missing VALUE operand")
                    }
                }
            }
            ii += 1
        }
        pi += 1
    }
    return Ok(errs)
}

fn assert_errors_equal(label: String, actual: DomainVec[String], expected: DomainVec[String]) -> Result[void, String] {
    if actual.len() != expected.len() {
        return Err(label + ": error count mismatch: actual=" + fmt_i64(actual.len()) + " expected=" + fmt_i64(expected.len()))
    }
    let mut i: i64 = 0
    while i < actual.len() {
        let a = actual.index_get(i)
        let e = expected.index_get(i)
        if a != e {
            return Err(label + ": error[" + fmt_i64(i) + "] mismatch: actual='" + a + "' expected='" + e + "'")
        }
        i += 1
    }
    return Ok(void)
}

// 1. Dense VALUE fast path must succeed without building sparse index (0 extra decodes).
fn test_dense_values() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.dense")?
    let start = u32_of(pool.insts.len())
    pool.insts.push(make_nop(0))
    pool.insts.push(make_nop(1))
    pool.insts.push(make_nop(2))
    let vals = DomainVec[u32].with_capacity(3)
    defer vals.drop()
    vals.push(0)
    vals.push(1)
    vals.push(2)
    push_expr_stmt(pool, vals)?
    let len = u32_of(pool.insts.len() - i64_of(start))
    push_pod_record(pool, "dense_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if !rep.ok || rep.errors.len() != 0 {
        return Err("test_dense_values: expected ok report")
    }
    if stats.index_builds != 0 || stats.extra_inst_decodes != 0 {
        return Err("test_dense_values: expected 0 index builds and 0 extra decodes, got builds=" +
            fmt_i64(stats.index_builds) + " decodes=" + fmt_i64(stats.extra_inst_decodes))
    }
    return Ok(void)
}

// 2. Valid sparse result_ids (including near-u32::MAX) must be accepted with one lazy scan.
fn test_valid_sparse_ids() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.sparse_ok")?
    let start = u32_of(pool.insts.len())
    pool.insts.push(make_nop(100000))
    pool.insts.push(make_nop(4294967294))
    let vals = DomainVec[u32].with_capacity(2)
    defer vals.drop()
    vals.push(100000)
    vals.push(4294967294)
    push_expr_stmt(pool, vals)?
    let len = u32_of(pool.insts.len() - i64_of(start))
    push_pod_record(pool, "sparse_ok_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if !rep.ok || rep.errors.len() != 0 {
        return Err("test_valid_sparse_ids: expected ok report")
    }
    if stats.index_builds != 1 || stats.extra_inst_decodes != i64_of(len) {
        return Err("test_valid_sparse_ids: unexpected stats builds=" +
            fmt_i64(stats.index_builds) + " decodes=" + fmt_i64(stats.extra_inst_decodes))
    }
    return Ok(void)
}

// 3. Non-existent sparse VALUE must be rejected with exact diagnostic.
fn test_missing_sparse_value() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.sparse_missing")?
    let start = u32_of(pool.insts.len())
    pool.insts.push(make_nop(100000))
    push_expr_stmt_one(pool, 777777)?
    let len = u32_of(pool.insts.len() - i64_of(start))
    push_pod_record(pool, "sparse_missing_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if rep.ok || rep.errors.len() != 1 {
        return Err("test_missing_sparse_value: expected 1 error")
    }
    if rep.errors.index_get(0) != "cbpir_verify: EXPR_STMT VALUE operand out of pod inst range" {
        return Err("test_missing_sparse_value: unexpected error message: " + rep.errors.index_get(0))
    }
    if stats.index_builds != 1 || stats.extra_inst_decodes != i64_of(len) {
        return Err("test_missing_sparse_value: unexpected stats")
    }
    return Ok(void)
}

// 4. CBPIR_NONE must be rejected immediately without building sparse index.
fn test_cbpir_none_fast_path() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.none")?
    let start = u32_of(pool.insts.len())
    pool.insts.push(make_nop(0))
    push_expr_stmt_one(pool, CBPIR_NONE)?
    let len = u32_of(pool.insts.len() - i64_of(start))
    push_pod_record(pool, "none_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if rep.ok || rep.errors.len() != 1 {
        return Err("test_cbpir_none_fast_path: expected 1 error")
    }
    if rep.errors.index_get(0) != "cbpir_verify: EXPR_STMT VALUE operand out of pod inst range" {
        return Err("test_cbpir_none_fast_path: unexpected error message")
    }
    if stats.index_builds != 0 || stats.extra_inst_decodes != 0 {
        return Err("test_cbpir_none_fast_path: expected 0 index builds and 0 extra decodes")
    }
    return Ok(void)
}

// 5. Multiple pods with shared and disjoint sparse result_ids must stay strictly isolated.
fn test_multi_pod_isolation() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.multi_pod")?

    // Pod 0: has 50000 (shared) and 50001 (pod-0 only), queries both -> valid.
    let s0 = u32_of(pool.insts.len())
    pool.insts.push(make_nop(50000))
    pool.insts.push(make_nop(50001))
    let v0 = DomainVec[u32].with_capacity(2)
    defer v0.drop()
    v0.push(50000)
    v0.push(50001)
    push_expr_stmt(pool, v0)?
    let l0 = u32_of(pool.insts.len() - i64_of(s0))
    push_pod_record(pool, "pod0", s0, l0)?

    // Pod 1: has 50000 (shared) and 50002 (pod-1 only), queries 50000 (ok), 50002 (ok), 50001 (error!).
    let s1 = u32_of(pool.insts.len())
    pool.insts.push(make_nop(50000))
    pool.insts.push(make_nop(50002))
    let v1 = DomainVec[u32].with_capacity(3)
    defer v1.drop()
    v1.push(50000)
    v1.push(50002)
    v1.push(50001)
    push_expr_stmt(pool, v1)?
    let l1 = u32_of(pool.insts.len() - i64_of(s1))
    push_pod_record(pool, "pod1", s1, l1)?

    // Pod 2: dense only, must not trigger an index build.
    let s2 = u32_of(pool.insts.len())
    pool.insts.push(make_nop(0))
    pool.insts.push(make_nop(1))
    push_expr_stmt_one(pool, 1)?
    let l2 = u32_of(pool.insts.len() - i64_of(s2))
    push_pod_record(pool, "pod2_dense", s2, l2)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if rep.ok || rep.errors.len() != 1 {
        return Err("test_multi_pod_isolation: expected exactly 1 error, got " + fmt_i64(rep.errors.len()))
    }
    if stats.index_builds != 2 || stats.extra_inst_decodes != i64_of(l0) + i64_of(l1) {
        return Err("test_multi_pod_isolation: unexpected stats builds=" +
            fmt_i64(stats.index_builds) + " decodes=" + fmt_i64(stats.extra_inst_decodes))
    }
    return Ok(void)
}

// 6. Repeated queries of the same sparse ID must scan the pod at most once.
fn test_repeated_sparse_queries() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.repeat")?
    let start = u32_of(pool.insts.len())
    pool.insts.push(make_nop(900000))
    let mut i: i64 = 0
    while i < 120 {
        push_expr_stmt_one(pool, 900000)?
        i += 1
    }
    let len = u32_of(pool.insts.len() - i64_of(start))
    push_pod_record(pool, "repeat_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if !rep.ok || rep.errors.len() != 0 {
        return Err("test_repeated_sparse_queries: expected ok report")
    }
    if stats.index_builds != 1 || stats.extra_inst_decodes != i64_of(len) {
        return Err("test_repeated_sparse_queries: expected 1 build and " + fmt_i64(i64_of(len)) +
            " extra decodes, got builds=" + fmt_i64(stats.index_builds) +
            " decodes=" + fmt_i64(stats.extra_inst_decodes))
    }
    return Ok(void)
}

// 7. Scale regression for 2,000 and 4,000 instructions: extra decodes stay strictly O(N).
fn run_scale_case(total_insts: i64) -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.scale_" + fmt_i64(total_insts))?
    let start = u32_of(pool.insts.len())
    let producers = total_insts / 2
    let consumers = total_insts - producers
    let sparse_base: i64 = 1000000
    let mut i: i64 = 0
    while i < producers {
        pool.insts.push(make_nop(u32_of(sparse_base + i * 7)))
        i += 1
    }
    i = 0
    while i < consumers {
        let target = u32_of(sparse_base + (i % producers) * 7)
        push_expr_stmt_one(pool, target)?
        i += 1
    }
    let len = u32_of(pool.insts.len() - i64_of(start))
    if i64_of(len) != total_insts {
        return Err("run_scale_case: constructed len mismatch")
    }
    push_pod_record(pool, "scale_fn", start, len)?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()
    let pair = cbpir_verify_detailed_with_value_index_stats(blob)
    let rep = pair.0
    let stats = pair.1
    defer rep.destroy()
    if !rep.ok || rep.errors.len() != 0 {
        return Err("run_scale_case(" + fmt_i64(total_insts) + "): expected ok report")
    }
    if stats.index_builds != 1 || stats.extra_inst_decodes != total_insts {
        return Err("run_scale_case(" + fmt_i64(total_insts) + "): expected builds=1 decodes=" +
            fmt_i64(total_insts) + ", got builds=" + fmt_i64(stats.index_builds) +
            " decodes=" + fmt_i64(stats.extra_inst_decodes))
    }
    return Ok(void)
}

// 8. Exact error list parity against legacy linear-scan oracle (including OOB pod inst slice).
fn test_legacy_error_parity() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let pkg = pool.intern_sym("test.parity")?

    // Pod 0: mixed dense, CBPIR_NONE, valid sparse, missing sparse, repeated missing sparse.
    let s0 = u32_of(pool.insts.len())
    pool.insts.push(make_nop(0))
    pool.insts.push(make_nop(200001))
    let v0 = DomainVec[u32].with_capacity(6)
    defer v0.drop()
    v0.push(0)
    v0.push(CBPIR_NONE)
    v0.push(200001)
    v0.push(200099)
    v0.push(200099)
    v0.push(200001)
    push_expr_stmt(pool, v0)?
    let l0 = u32_of(pool.insts.len() - i64_of(s0))
    push_pod_record(pool, "parity_pod0", s0, l0)?

    // Pod 1: references pod0's sparse ID 200001 (must fail) and its own 300001 (must pass)
    // Keep slices valid so structural validation reaches the VALUE checks.
    let s1 = u32_of(pool.insts.len())
    pool.insts.push(make_nop(300001))
    let v1 = DomainVec[u32].with_capacity(3)
    defer v1.drop()
    v1.push(300001)
    v1.push(200001)
    v1.push(CBPIR_NONE)
    push_expr_stmt(pool, v1)?
    let actual_l1 = pool.insts.len() - i64_of(s1)
    push_pod_record(pool, "parity_pod1", s1, u32_of(actual_l1))?

    let blob = pool.serialize(0, pkg, 0, false)?
    defer blob.drop()

    let rep = cbpir_verify_detailed(blob)
    defer rep.destroy()
    let expected = legacy_collect_pod_errors(blob)?
    defer expected.drop()

    if rep.ok {
        return Err("test_legacy_error_parity: expected errors")
    }
    assert_errors_equal("test_legacy_error_parity", rep.errors, expected)?

    // A malformed slice is rejected before per-pod verification begins.
    let mut pod = pool.pods.index_get(1)
    pod.insts_len = u32_of(actual_l1 + 2)
    let mut pods = pool.pods
    pods.index_set(1, pod)
    let invalid = pool.serialize(0, pkg, 0, false)?
    defer invalid.drop()
    let rejected = cbpir_verify_detailed_with_value_index_stats(invalid)
    defer rejected.0.destroy()
    if rejected.0.ok || rejected.0.errors.len() != 1 ||
       rejected.0.errors.index_get(0) != "cbpir: pod slice out of bounds" ||
       rejected.1.index_builds != 0 {
        return Err("malformed pod must fail structural validation before indexing")
    }
    return Ok(void)
}

fn check() -> Result[void, String] {
    test_dense_values()?
    test_valid_sparse_ids()?
    test_missing_sparse_value()?
    test_cbpir_none_fast_path()?
    test_multi_pod_isolation()?
    test_repeated_sparse_queries()?
    run_scale_case(2000)?
    run_scale_case(4000)?
    test_legacy_error_parity()?
    return Ok(void)
}

fn main() -> i64 {
    check() catch err {
        println(err)
        return 1
    }
    println("cbpir_value_index_ok")
    return 0
}
'''


class CbpirValueIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r18-cbpir-val-idx-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_sparse_value_index_correctness_and_complexity(self):
        case_dir = Path(tempfile.mkdtemp(prefix="cbpir-val-idx-", dir=self.root))
        src = case_dir / "main.kova"
        src.write_text(KOVA_HARNESS, encoding="utf-8")
        exe_name = "cbpir_val_idx.exe" if os.name == "nt" else "cbpir_val_idx"
        exe = case_dir / exe_name
        cache = tempfile.mkdtemp(prefix="cache-", dir=case_dir)
        env = dict(
            os.environ,
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=cache,
            KEEL_GLOBAL_CACHE_DIR=cache,
            KOVA_LOCAL_CACHE_DIR=cache,
            KEEL_LOCAL_CACHE_DIR=cache,
        )
        build = subprocess.run(
            [str(KOVA), "build", "--opt=0", str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
        )
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(
            run.returncode,
            0,
            f"harness failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        self.assertEqual(run.stdout.replace("\r\n", "\n").strip(), "cbpir_value_index_ok")


if __name__ == "__main__":
    unittest.main()
