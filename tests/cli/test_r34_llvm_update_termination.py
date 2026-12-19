"""Regression tests for LLVM UPDATE lowering when RHS terminates the block (R34 PR-02)."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

LLVM_MODES = (
    ("--backend=llvm", "--verify-llvm", "--opt=0"),
    ("--backend=llvm", "--verify-llvm", "--opt=2"),
)


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR definition for function matching {fn_suffix!r}")
    return match.group(0)


CBPIR_DRIVER = """\
package r34_llvm_update_termination_cbpir

import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_NONE, CBPIR_OP_CONST, CBPIR_OP_IF_EXPR,
    CBPIR_OP_LET, CBPIR_OP_RETURN, CBPIR_OP_UPDATE, CBPIR_OP_VAR, CBPIR_TY_BOOL,
    CBPIR_TY_I64, CBPIR_TY_VOID, CBPIR_UPD_ADD, CBPIR_XTAG_SYM, CBPIR_XTAG_VALUE,
    CbpirBlock, CbpirField, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
}
import stage1.pir.cbpir_verify.{cbpir_verify}
import stage1.llvm_ir_lower.{LilLowerOptions, LilTarget, lil_lower_pir_blob_to_ll}

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn build_module() -> Result[String, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let t_bool = pool.intern_type("bool", prim_ty(CBPIR_TY_BOOL))?

    let s_fn_both = pool.intern_sym("upd_rhs_both_terminate")?
    let s_fn_direct = pool.intern_sym("upd_rhs_direct_return")?
    let s_fn_one = pool.intern_sym("upd_rhs_one_branch_continues")?
    let s_cond = pool.intern_sym("cond")?
    let s_x = pool.intern_sym("x")?

    let c5 = pool.intern_const_scalar(5, CBPIR_CONST_INT, t_i64)?
    let c10 = pool.intern_const_scalar(10, CBPIR_CONST_INT, t_i64)?
    let c77 = pool.intern_const_scalar(77, CBPIR_CONST_INT, t_i64)?
    let c101 = pool.intern_const_scalar(101, CBPIR_CONST_INT, t_i64)?
    let c202 = pool.intern_const_scalar(202, CBPIR_CONST_INT, t_i64)?
    let c303 = pool.intern_const_scalar(303, CBPIR_CONST_INT, t_i64)?

    // ------------------------------------------------------------------
    // Function 0: upd_rhs_both_terminate(cond: bool) -> i64
    //   let mut x: i64 = 10
    //   x += if cond { return 101 } else { return 202 }
    //   return x
    // ------------------------------------------------------------------
    let p0_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_cond, type_id: t_bool, align: 1, flags: 0 })

    let upd0_es = pool.push_extra(CBPIR_XTAG_SYM)?
    let _ = pool.push_extra(s_x)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(7)?

    let f0_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c10, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LET, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: s_x, op1: 0, op2: t_i64, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_VAR, flags: 0, result_id: 2, type_id: t_bool, op0: s_cond, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 3, type_id: t_i64, op0: c101, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 3, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 5, type_id: t_i64, op0: c202, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_IF_EXPR, flags: 0, result_id: 7, type_id: t_i64, op0: 2, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_UPDATE, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: upd0_es, op1: 4, op2: CBPIR_UPD_ADD, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_VAR, flags: 0, result_id: 9, type_id: t_i64, op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 9, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let f0_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f0_b0 = pool.push_extra(1)?
    let _ = pool.push_extra(8)?
    let _ = pool.push_extra(10)?
    let f0_b1 = pool.push_extra(4)?
    let f0_b2 = pool.push_extra(6)?
    pool.blocks.push(CbpirBlock { insts_start: f0_b0, insts_len: 3, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })
    pool.blocks.push(CbpirBlock { insts_start: f0_b1, insts_len: 1, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })
    pool.blocks.push(CbpirBlock { insts_start: f0_b2, insts_len: 1, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_both, link_sym: s_fn_both, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p0_start, params_len: 1, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: f0_blk_start, blocks_len: 3, insts_start: f0_inst_start, insts_len: 11,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 1: upd_rhs_direct_return() -> i64
    //   let mut x: i64 = 10
    //   x += (return 77)
    //   return x
    // ------------------------------------------------------------------
    let upd1_es = pool.push_extra(CBPIR_XTAG_SYM)?
    let _ = pool.push_extra(s_x)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(3)?

    let f1_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c10, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LET, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: s_x, op1: 0, op2: t_i64, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 2, type_id: t_i64, op0: c77, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 2, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_UPDATE, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: upd1_es, op1: 4, op2: CBPIR_UPD_ADD, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_VAR, flags: 0, result_id: 5, type_id: t_i64, op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let f1_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f1_b0 = pool.push_extra(1)?
    let _ = pool.push_extra(4)?
    let _ = pool.push_extra(6)?
    pool.blocks.push(CbpirBlock { insts_start: f1_b0, insts_len: 3, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_direct, link_sym: s_fn_direct, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 1, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 1, blocks_start: f1_blk_start, blocks_len: 1, insts_start: f1_inst_start, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 2: upd_rhs_one_branch_continues(cond: bool) -> i64
    //   let mut x: i64 = 10
    //   x += if cond { 5 } else { return 303 }
    //   return x
    // ------------------------------------------------------------------
    let p2_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_cond, type_id: t_bool, align: 1, flags: 0 })

    let upd2_es = pool.push_extra(CBPIR_XTAG_SYM)?
    let _ = pool.push_extra(s_x)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(6)?

    let f2_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c10, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LET, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: s_x, op1: 0, op2: t_i64, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_VAR, flags: 0, result_id: 2, type_id: t_bool, op0: s_cond, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 3, type_id: t_i64, op0: c5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 4, type_id: t_i64, op0: c303, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 4, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_IF_EXPR, flags: 0, result_id: 6, type_id: t_i64, op0: 2, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_UPDATE, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: upd2_es, op1: 4, op2: CBPIR_UPD_ADD, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_VAR, flags: 0, result_id: 8, type_id: t_i64, op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 8, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let f2_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f2_b0 = pool.push_extra(1)?
    let _ = pool.push_extra(7)?
    let _ = pool.push_extra(9)?
    let f2_b2 = pool.push_extra(5)?
    pool.blocks.push(CbpirBlock { insts_start: f2_b0, insts_len: 3, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })
    pool.blocks.push(CbpirBlock { insts_start: 0, insts_len: 0, tail_inst: 3, cleanups_start: 0, cleanups_len: 0, flags: 0 })
    pool.blocks.push(CbpirBlock { insts_start: f2_b2, insts_len: 1, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_one, link_sym: s_fn_one, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p2_start, params_len: 1, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 2, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 2, blocks_start: f2_blk_start, blocks_len: 3, insts_start: f2_inst_start, insts_len: 10,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    let blob = pool.serialize(0, CBPIR_NONE, CBPIR_NONE, false)?
    defer blob.drop()

    let rep = cbpir_verify(blob)?
    rep.destroy()

    let res_o0 = lil_lower_pir_blob_to_ll(blob, LilLowerOptions {
        target: LilTarget { kind: 1, triple: "", data_layout: "" },
        entry: false, line_tables: false, optimized: false, split_dwarf_name: "",
    })
    if res_o0.diagnostic != "" {
        return Err("O0 lowering failed: " + res_o0.diagnostic)
    }

    let res_o2 = lil_lower_pir_blob_to_ll(blob, LilLowerOptions {
        target: LilTarget { kind: 1, triple: "", data_layout: "" },
        entry: false, line_tables: false, optimized: true, split_dwarf_name: "",
    })
    if res_o2.diagnostic != "" {
        return Err("O2 lowering failed: " + res_o2.diagnostic)
    }

    return Ok(res_o0.ll)
}

fn main() -> i64 {
    let ll = build_module() catch err {
        println(err)
        return 1
    }
    println(ll)
    return 0
}
"""


class LlvmUpdateTerminationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r34-llvm-update-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def build(self, source: str, flags: tuple[str, ...], name: str = "prog") -> Path:
        case_dir = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self.root))
        src = case_dir / "main.kova"
        src.write_text(source, encoding="utf-8")
        exe_name = f"{name}.exe" if os.name == "nt" else name
        exe = case_dir / exe_name
        cache = tempfile.mkdtemp(prefix="cache-", dir=case_dir)
        env = dict(
            os.environ,
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=cache,
            KEEL_GLOBAL_CACHE_DIR=cache,
            KOVA_LOCAL_CACHE_DIR=cache,
            KEEL_LOCAL_CACHE_DIR=cache,
            KEEL_FRONTEND_CACHE="0",
            KEEL_CGU_CACHE="0",
            KEEL_CGU_COUNT="1",
        )
        result = subprocess.run(
            [str(KOVA), "build", *flags, str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"flags={flags}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return exe

    def run_exe(self, exe: Path) -> str:
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        return run.stdout.replace("\r\n", "\n")

    def test_scalar_integer_and_float_compound_assignments(self):
        source = """\
package r34_scalar_updates

fn bump_i64(mut calls: i64, val: i64) -> i64 {
    calls += 1
    return val
}

fn bump_f64(mut calls: i64, val: f64) -> f64 {
    calls += 1
    return val
}

fn main() -> i64 {
    let mut calls: i64 = 0
    let mut x: i64 = 20
    x += bump_i64(mut calls, 5)
    assert_eq(x, 25)
    assert_eq(calls, 1)

    x -= bump_i64(mut calls, 7)
    assert_eq(x, 18)
    assert_eq(calls, 2)

    x *= bump_i64(mut calls, 3)
    assert_eq(x, 54)
    assert_eq(calls, 3)

    x /= bump_i64(mut calls, 9)
    assert_eq(x, 6)
    assert_eq(calls, 4)

    x %= bump_i64(mut calls, 4)
    assert_eq(x, 2)
    assert_eq(calls, 5)

    x |= bump_i64(mut calls, 5)
    assert_eq(x, 7)
    x &= bump_i64(mut calls, 3)
    assert_eq(x, 3)
    x ^= bump_i64(mut calls, 6)
    assert_eq(x, 5)
    x <<= bump_i64(mut calls, 2)
    assert_eq(x, 20)
    x >>= bump_i64(mut calls, 1)
    assert_eq(x, 10)
    assert_eq(calls, 10)

    let mut f: f64 = 2.5
    f += bump_f64(mut calls, 1.5)
    f *= bump_f64(mut calls, 3.0)
    f -= bump_f64(mut calls, 2.0)
    f /= bump_f64(mut calls, 2.0)
    assert_eq(calls, 14)
    if f != 5.0 {
        return 1
    }
    return 0
}
"""
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="scalar_updates")
                self.run_exe(exe)

    def test_update_rhs_try_ok_and_err_paths(self):
        source = """\
package r34_try_updates

fn fallible_i64(ok: bool, val: i64, mut evals: i64) -> Result[i64, i64] {
    evals += 1
    if !ok {
        return Err(77)
    }
    return Ok(val)
}

fn fallible_f64(ok: bool, val: f64, mut evals: i64) -> Result[f64, i64] {
    evals += 1
    if !ok {
        return Err(88)
    }
    return Ok(val)
}

fn apply_i64_try(ok: bool, mut evals: i64) -> Result[i64, i64] {
    let mut acc: i64 = 10
    acc += fallible_i64(ok, 15, mut evals)?
    return Ok(acc)
}

fn apply_f64_try(ok: bool, mut evals: i64) -> Result[f64, i64] {
    let mut acc: f64 = 2.5
    acc += fallible_f64(ok, 1.5, mut evals)?
    return Ok(acc)
}

fn main() -> i64 {
    let mut evals: i64 = 0
    let ok_val = apply_i64_try(true, mut evals) catch { return 1 }
    assert_eq(ok_val, 25)
    assert_eq(evals, 1)

    let mut err_code: i64 = 0
    if let Err(err) = apply_i64_try(false, mut evals) {
        err_code = err
    } else {
        return 4
    }
    assert_eq(err_code, 77)
    assert_eq(evals, 2)

    let ok_f = apply_f64_try(true, mut evals) catch { return 2 }
    if ok_f != 4.0 {
        return 3
    }
    assert_eq(evals, 3)

    let mut f_err_code: i64 = 0
    if let Err(err) = apply_f64_try(false, mut evals) {
        f_err_code = err
    } else {
        return 5
    }
    assert_eq(f_err_code, 88)
    assert_eq(evals, 4)
    return 0
}
"""
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="try_updates")
                self.run_exe(exe)

    def test_update_rhs_conditional_one_branch_terminates(self):
        source = """\
package r34_if_one_terminates

fn update_if_else_returns(take_then: bool, mut evals: i64) -> i64 {
    let mut x: i64 = 10
    x += if take_then {
        evals += 1
        5
    } else {
        evals += 1
        return x + 100
    }
    return x
}

fn main() -> i64 {
    let mut evals: i64 = 0
    assert_eq(update_if_else_returns(true, mut evals), 15)
    assert_eq(evals, 1)
    assert_eq(update_if_else_returns(false, mut evals), 110)
    assert_eq(evals, 2)
    return 0
}
"""
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="if_one_terminates")
                self.run_exe(exe)

    def test_cbpir_terminating_update_rhs_skips_writeback(self):
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(CBPIR_DRIVER, (*flags, "--self-link"), name="cbpir_driver")
                ir = self.run_exe(exe)

                # 1. Both branches of IF_EXPR terminate: no binary op or writeback store.
                fn_both = extract_function_ir(ir, "upd_rhs_both_terminate")
                self.assertIn("ret i64 101", fn_both, fn_both)
                self.assertIn("ret i64 202", fn_both, fn_both)
                self.assertNotRegex(fn_both, r"(?m)^\s*%[^\s=]+\s*=\s*(?:add\b|call\s+\{[^}]*\}\s+@llvm\.sadd\.with\.overflow\.)", fn_both)
                stores_both = re.findall(r"(?m)^\s*store\s+i64\b", fn_both)
                self.assertEqual(len(stores_both), 1, f"Expected only initial store in {fn_both}")

                # 2. Direct terminating RETURN as UPDATE RHS: no binary op or writeback store.
                fn_direct = extract_function_ir(ir, "upd_rhs_direct_return")
                self.assertIn("ret i64 77", fn_direct, fn_direct)
                self.assertNotRegex(fn_direct, r"(?m)^\s*%[^\s=]+\s*=\s*(?:add\b|call\s+\{[^}]*\}\s+@llvm\.sadd\.with\.overflow\.)", fn_direct)
                stores_direct = re.findall(r"(?m)^\s*store\s+i64\b", fn_direct)
                self.assertEqual(len(stores_direct), 1, f"Expected only initial store in {fn_direct}")

                # 3. One branch continues: UPDATE still emits add and writeback store.
                fn_one = extract_function_ir(ir, "upd_rhs_one_branch_continues")
                self.assertIn("ret i64 303", fn_one, fn_one)
                self.assertRegex(fn_one, r"(?m)^\s*%[^\s=]+\s*=\s*(?:add\b|call\s+\{[^}]*\}\s+@llvm\.sadd\.with\.overflow\.)", fn_one)
                stores_one = re.findall(r"(?m)^\s*store\s+i64\b", fn_one)
                self.assertGreaterEqual(len(stores_one), 2, f"Expected writeback store in {fn_one}")


if __name__ == "__main__":
    unittest.main()
