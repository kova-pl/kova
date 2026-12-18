"""Exercise native folding, checked traps and CBPIR result lookup."""
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
DEBUG = [("--opt=0",)]
if platform.system() == "Darwin" and platform.machine() in ("arm64", "aarch64"):
    DEBUG.append(("--opt=0", "--backend=direct"))


class IcfAndPreopt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-preopt-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def build(self, source, flags, disabled=False):
        src = self.root / "main.kova"
        src.write_text(source)
        exe = self.root / ("baseline" if disabled else "optimized")
        cache = tempfile.mkdtemp(dir=self.root)
        env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_DIRECT_TRACE="1",
                   KOVA_GLOBAL_CACHE_DIR=cache, KEEL_GLOBAL_CACHE_DIR=cache,
                   KOVA_LOCAL_CACHE_DIR=cache, KEEL_LOCAL_CACHE_DIR=cache)
        for name in ("KOVA_NO_MERGE_FUNCTIONS", "KOVA_NO_ICF", "KOVA_DEBUG_BACKEND"):
            env.pop(name, None)
        if disabled:
            env.update(KOVA_NO_MERGE_FUNCTIONS="1", KOVA_NO_ICF="1")
        result = subprocess.run([KOVA, "build", *flags, src, "-o", exe,
                                 f"--global-cache-dir={cache}"],
                                capture_output=True, text=True, env=env, timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr)
        if "--backend=direct" in flags:
            self.assertIn("backend=direct-aarch64", result.stderr)
        return exe

    def output(self, exe):
        run = subprocess.run([exe], capture_output=True, timeout=240)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_parameters(self):
        source = """
fn f(a: i64, b: i64) -> i64 { let zero = 0; return a + b + zero }
fn product(a: i64, b: i64) -> i64 { let one = 1; return a * b * one }
fn invert(flag: bool) -> bool { let t = true; return !flag && t }
fn main() {
    print_i64(f(37, 19))
    print_i64(product(-7, 13))
    print_bool(invert(true))
    print_bool(invert(false))
}
"""
        for flags in DEBUG + [("--release",)]:
            with self.subTest(flags=flags):
                self.assertEqual(self.output(self.build(source, flags)), b"56\n-91\nfalse\ntrue\n")

    def test_constant_branches_and_wrappers(self):
        source = """
fn unpack(x: i64) -> Result[i64, String] {
    if x < 0 { return Err("negative") }
    let a = Ok(x)?
    let b = Some(a) ?? 100
    let c = None ?? 5
    return Ok(b + c)
}
fn opt(x: i64) -> Option[i64] { let a = Some(x)?; return Some(a + 1) }
fn main() {
    let mut n = 0
    for i in [1, 2] { n += i }
    if true { n += 4 }
    if false { n += 99 }
    let x = if !false && 2 < 3 { n } else { 0 }
    let v = unpack(x) catch { return }
    if let Some(value) = opt(v) { print_i64(value) }
    let high: u64 = 18446744073709551615
    print_i64(if high > 1 { 17 } else { 99 })
}
"""
        for flags in DEBUG + [("--release",)]:
            with self.subTest(flags=flags):
                self.assertEqual(self.output(self.build(source, flags)), b"13\n17\n")

    def test_sparse_ssa(self):
        # Structured HIR often numbers results by instruction index. Construct
        # raw SSA explicitly so the first two indices really are parameters.
        source = """
import stage1.pir.cbpir_preopt.{cbpir_preopt_pool}
import stage1.pir.cbpir_format.{
    CbpirInternPool, CbpirFuncDecl, CbpirInst, CbpirPod, CbpirType,
    CBPIR_NONE, CBPIR_CONST_INT, CBPIR_OP_CONST, CBPIR_OP_ADD, CBPIR_OP_MUL,
    CBPIR_OP_VAR, CBPIR_OP_COPY, CBPIR_TY_I64, CBPIR_TY_I32,
}
fn prim(k: u8) -> CbpirType {
    return CbpirType { kind: k, flags: 0, tag_bits: 0, align: 0, name_sym: CBPIR_NONE,
        pkg_fp_sym: CBPIR_NONE, first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0 }
}
fn emit(p: CbpirInternPool, op: u16, id: u32, t: u32, a: u32, b: u32) {
    p.insts.push(CbpirInst { opcode: op, flags: 0, result_id: id, type_id: t,
        op0: a, op1: b, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
}
fn check(large: bool) -> Result[void, String] {
    let p = CbpirInternPool.create()?
    defer p.destroy()
    let t = p.intern_type("i64", prim(CBPIR_TY_I64))?
    let small = p.intern_type("i32", prim(CBPIR_TY_I32))?
    let zero = p.intern_const_scalar(0, CBPIR_CONST_INT, t)?
    let one = p.intern_const_scalar(1, CBPIR_CONST_INT, t)?
    let name = p.intern_sym("probe")?
    p.funcs.push(CbpirFuncDecl { name_sym: name, link_sym: name, export_sym: CBPIR_NONE,
        ret_type: t, params_start: 0, params_len: 2, decl_span: 0, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 0, effect_mask: 0 })
    p.pods.push(CbpirPod { fn_id: 0, blocks_start: 0, blocks_len: 1, insts_start: 0,
        insts_len: 13, spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: 0, entry_block: 0, reserved: 0 })
    emit(p, CBPIR_OP_CONST, 2, t, zero, 0)
    emit(p, CBPIR_OP_CONST, 3, t, one, 0)
    emit(p, CBPIR_OP_ADD, 4, t, 0, 1)
    emit(p, CBPIR_OP_MUL, 5, t, 0, 1)
    emit(p, CBPIR_OP_ADD, 6, t, 2, 7)
    emit(p, CBPIR_OP_CONST, 7, t, one, 0)
    emit(p, CBPIR_OP_CONST, 8, t, one, 0)
    emit(p, CBPIR_OP_CONST, 8, t, zero, 0)
    emit(p, CBPIR_OP_ADD, 9, t, 8, 3)
    emit(p, CBPIR_OP_VAR, 10, small, name, 0)
    emit(p, CBPIR_OP_ADD, 11, t, 10, 2)
    emit(p, CBPIR_OP_ADD, 12, t, 4, 2)
    emit(p, CBPIR_OP_ADD, if large { 70000 } else { 13 }, t, 2, 3)
    cbpir_preopt_pool(p)?
    assert(p.insts.index_get(2).opcode == CBPIR_OP_ADD)
    assert(p.insts.index_get(3).opcode == CBPIR_OP_MUL)
    assert(p.insts.index_get(4).opcode == CBPIR_OP_ADD)
    assert(p.insts.index_get(8).opcode == CBPIR_OP_ADD)
    assert(p.insts.index_get(10).opcode == CBPIR_OP_ADD)
    if large {
        assert(p.insts.index_get(11).opcode == CBPIR_OP_ADD)
        assert(p.insts.index_get(12).opcode == CBPIR_OP_ADD)
    } else {
        assert(p.insts.index_get(11).opcode == CBPIR_OP_COPY)
        assert(p.insts.index_get(12).opcode == CBPIR_OP_CONST)
        assert(p.insts.index_get(12).op0 == one)
    }
    return Ok(void)
}
fn main() -> i64 {
    check(false) catch { return 1 }
    check(true) catch { return 2 }
    return 0
}
"""
        self.output(self.build(source, ("--opt=0",)))

    def test_checked_overflow(self):
        source = "fn main() { let x: i64 = 9223372036854775807 + 1; print_i64(x) }"
        for flags in DEBUG:
            with self.subTest(flags=flags):
                exe = self.build(source, flags)
                run = subprocess.run([exe], capture_output=True, timeout=240,
                                     env=dict(os.environ, KEEL_CRASH_OUT=str(self.root / "trap")))
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(b"arithmetic overflow", run.stderr)

    def test_release_duplicate_functions(self):
        (self.root / "mod.kova").write_text('Mod { name: "icf_test" }\n')
        workers = self.root / "workers"
        workers.mkdir()
        body = """
    let mut acc = (x ^ y) & 65535
    let mut b = (x + 17) & 32767
    let mut i: i64 = 0
    while i < 24 {
        acc = (((acc & 65535) * 131) + i) ^ (acc >> 3)
        b = (((b & 32767) * 73) + (acc & 1023)) ^ (b >> 2)
        acc = (acc ^ b) & 1048575
        i += 1
    }
    return acc + (b & 4095)
"""
        # Span a full 16 KiB Mach-O page even when segment padding absorbs savings.
        count = 192
        functions = [f"pub fn dup_{i}(x: i64, y: i64) -> i64 {{{body}}}\n" for i in range(count)]
        (workers / "w.kova").write_text("package workers\n" + "".join(functions))
        calls = " + ".join(f"workers.dup_{i}(19, {i + 1})" for i in range(count))
        source = f"package main\nimport workers\nfn main() {{ print_i64({calls}) }}\n"
        on = self.build(source, ("--release",))
        off = self.build(source, ("--release",), disabled=True)
        expected = self.output(off)
        self.assertGreater(int(expected), 0)
        self.assertEqual(self.output(on), expected)
        saved = off.stat().st_size - on.stat().st_size
        print(f"Release bytes {off.stat().st_size} -> {on.stat().st_size}, saved {saved}")
        self.assertGreaterEqual(saved, 1024)


if __name__ == "__main__":
    unittest.main()
