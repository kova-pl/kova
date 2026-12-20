"""Regression tests for value-producing tail expressions in void functions (PR-01)."""
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

CORE_MODES = [("--opt=0",), ("--release",)]
HAS_DIRECT_BACKEND = (
    (platform.system() == "Darwin" and platform.machine().lower() in ("arm64", "aarch64"))
    or (os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64"))
)
if HAS_DIRECT_BACKEND:
    CORE_MODES.append(("--opt=0", "--backend=direct-strict"))

LLVM_MODES = [("--opt=0",), ("--release",)]


class VoidTailExprTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r8-void-tail-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def build(self, source, flags, name="prog"):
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
        )
        result = subprocess.run(
            [str(KOVA), "build", *flags, str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(result.returncode, 0, f"flags={flags}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")
        return exe

    def run_exe(self, exe):
        run = subprocess.run([str(exe)], capture_output=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout.replace(b"\r\n", b"\n")

    def test_void_tail_value_call_and_method_mutation(self):
        source = """
struct Counter {
    val: i64,
}

impl Counter {
    fn add_and_get(mut self, delta: i64) -> i64 {
        self.val = self.val + delta
        return self.val
    }
}

fn log_and_ret(x: i64) -> i64 {
    print_i64(x)
    return x * 2
}

fn void_tail_call(x: i64) {
    log_and_ret(x)
}

fn bump_tail(mut c: Counter, delta: i64) {
    c.add_and_get(delta)
}

fn emit_void(x: i64) {
    print_i64(x)
}

fn normal_void_stmts() {
    emit_void(101)
    emit_void(102)
}

fn compute_tail(a: i64, b: i64) -> i64 {
    a + b
}

fn main() {
    void_tail_call(41)
    let mut c = Counter { val: 10 }
    bump_tail(mut c, 7)
    print_i64(c.val)
    normal_void_stmts()
    print_i64(compute_tail(19, 23))
}
"""
        expected = b"41\n17\n101\n102\n42\n"
        for flags in CORE_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="core_tail")
                self.assertEqual(self.run_exe(exe), expected)

    def test_void_tail_with_defer_order(self):
        source = """
fn mark_step(step: i64) -> i64 {
    print_i64(step)
    return step
}

fn void_tail_with_defer() {
    defer { print_i64(2) }
    defer { print_i64(1) }
    mark_step(0)
}

fn main() {
    void_tail_with_defer()
}
"""
        expected = b"0\n1\n2\n"
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="defer_tail")
                self.assertEqual(self.run_exe(exe), expected)

    def test_lifted_closure_void_tail_expr(self):
        source = """
fn log_and_ret(x: i64) -> i64 {
    print_i64(x)
    return x + 1
}

fn main() {
    let base: i64 = 30
    let f = |delta: i64| {
        log_and_ret(base + delta)
    }
    f(5)
}
"""
        expected = b"35\n"
        for flags in LLVM_MODES:
            with self.subTest(flags=flags):
                exe = self.build(source, flags, name="closure_tail")
                self.assertEqual(self.run_exe(exe), expected)

    def test_cbpir_verify_expr_stmt_invariants(self):
        source = """
import stage1.kova_hir_pool.{HirTargetLayout, PkgExports}
import stage1.kova_hir_borrow.{lower_source_to_hir}
import stage1.pir.cbpir_format.{
    CBPIR_OP_EXPR_STMT, CBPIR_XTAG_TYPE, CBPIR_XTAG_VALUE,
    cbpir_read_extra_u32, cbpir_read_inst, cbpir_read_section_dir,
}
import stage1.pir.cbpir_verify.{cbpir_verify, cbpir_verify_detailed}
import stage1.pir.hir_to_cbpir.{hir_emit_cbpir}
import stage1.storage.bytes.{DomainBytes}

fn write_u32_le(blob: DomainBytes, off: i64, val: u32) -> Result[void, String] {
    let v = builtin.to[i64](val)
    let mut k: i64 = 0
    while k < 4 {
        blob.set(off + k, builtin.truncate[u8]((v >> (k * 8)) & 255)) catch {
            return Err("bytes set failed")
        }
        k += 1
    }
    return Ok(void)
}

fn check() -> Result[void, String] {
    let sample = "package demo.r8_void_tail\\n" +
        "fn effect(x: i64) -> i64 { return x + 1 }\\n" +
        "pub fn entry(x: i64) {\\n" +
        "    effect(x)\\n" +
        "}\\n"

    let empty_exp = PkgExports.empty()
    defer empty_exp.destroy()
    let hir = lower_source_to_hir(sample, "r8_void_tail.kova", 1, empty_exp, HirTargetLayout.host_default())
    defer hir.destroy()
    if hir.error_count() > 0 {
        return Err("unexpected HIR error")
    }

    let blob = hir_emit_cbpir(hir, false)?
    defer blob.drop()

    let ok_rep = cbpir_verify(blob)?
    ok_rep.destroy()

    let ins_dir = cbpir_read_section_dir(blob, 9)?
    let ext_dir = cbpir_read_section_dir(blob, 10)?
    let ins_count = builtin.bitcast[i64](ins_dir.count)
    let ext_count = builtin.bitcast[i64](ext_dir.count)
    let ins_off = builtin.bitcast[i64](ins_dir.offset)
    let ext_off = builtin.bitcast[i64](ext_dir.offset)

    let mut found_idx: i64 = -1
    let mut found_op0: u32 = 0
    let mut found_op1: u32 = 0
    let mut i: i64 = 0
    while i < ins_count {
        let ins = cbpir_read_inst(blob, builtin.truncate[u32](builtin.bitcast[u64](i)))?
        if ins.opcode == CBPIR_OP_EXPR_STMT {
            found_idx = i
            found_op0 = ins.op0
            found_op1 = ins.op1
            break
        }
        i += 1
    }
    if found_idx < 0 { return Err("missing CBPIR_OP_EXPR_STMT") }
    if found_op1 != 2 { return Err("expected EXPR_STMT op1 == 2") }
    let tag0 = cbpir_read_extra_u32(blob, found_op0)?
    if tag0 != CBPIR_XTAG_VALUE { return Err("expected CBPIR_XTAG_VALUE at op0") }

    let op0_off = ins_off + found_idx * 32 + 12
    let op1_off = ins_off + found_idx * 32 + 16

    // Tamper 1: op1 = 0 (empty tagged args) must be rejected.
    let bad_empty = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_empty.drop()
    write_u32_le(bad_empty, op1_off, 0)?
    let rep_empty = cbpir_verify_detailed(bad_empty)
    defer rep_empty.destroy()
    if rep_empty.ok { return Err("verifier accepted EXPR_STMT with op1=0") }

    // Tamper 2: op1 = 1 (truncated tagged arg) must be rejected.
    let bad_trunc = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_trunc.drop()
    write_u32_le(bad_trunc, op1_off, 1)?
    let rep_trunc = cbpir_verify_detailed(bad_trunc)
    defer rep_trunc.destroy()
    if rep_trunc.ok { return Err("verifier accepted truncated EXPR_STMT tagged arg") }

    // Tamper 3: extra range out of bounds must be rejected.
    let bad_oob = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_oob.drop()
    write_u32_le(bad_oob, op0_off, builtin.truncate[u32](builtin.bitcast[u64](ext_count)))?
    write_u32_le(bad_oob, op1_off, 2)?
    let rep_oob = cbpir_verify_detailed(bad_oob)
    defer rep_oob.destroy()
    if rep_oob.ok { return Err("verifier accepted OOB EXPR_STMT extra slice") }

    // Tamper 4: u32 addition wrap-around (op0 = 0xFFFFFFFF, op1 = 2) must be rejected.
    let bad_wrap = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_wrap.drop()
    write_u32_le(bad_wrap, op0_off, 4294967295)?
    write_u32_le(bad_wrap, op1_off, 2)?
    let rep_wrap = cbpir_verify_detailed(bad_wrap)
    defer rep_wrap.destroy()
    if rep_wrap.ok { return Err("verifier accepted u32-wrapping EXPR_STMT extra slice") }

    // Tamper 5: non-VALUE tagged arg only must be rejected.
    let bad_noval = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_noval.drop()
    let extra_tag_off = ext_off + builtin.to[i64](found_op0) * 4
    write_u32_le(bad_noval, extra_tag_off, CBPIR_XTAG_TYPE)?
    let rep_noval = cbpir_verify_detailed(bad_noval)
    defer rep_noval.destroy()
    if rep_noval.ok { return Err("verifier accepted EXPR_STMT without VALUE operand") }

    // Tamper 6: VALUE operand out of pod inst range must be rejected.
    let bad_val = blob.slice(0, blob.len()) catch { return Err("bytes slice failed") }
    defer bad_val.drop()
    let extra_val_off = ext_off + (builtin.to[i64](found_op0) + 1) * 4
    write_u32_le(bad_val, extra_val_off, 999999)?
    let rep_val = cbpir_verify_detailed(bad_val)
    defer rep_val.destroy()
    if rep_val.ok { return Err("verifier accepted EXPR_STMT with out-of-range VALUE id") }

    return Ok(void)
}

fn main() -> i64 {
    check() catch { return 1 }
    return 0
}
"""
        exe = self.build(source, ("--opt=0",), name="verify_expr_stmt")
        self.run_exe(exe)


if __name__ == "__main__":
    unittest.main()
