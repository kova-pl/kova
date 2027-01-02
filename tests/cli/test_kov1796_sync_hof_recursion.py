"""CLI & runtime regressions for KOV-1796: indirect fn-ptr ABI and pure synchronous
higher-order recursion without coroutine frame allocation or frame-budget traps."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


SYNC_REC_LIBRARY_BODY = """
pub struct BigExpr {
    pub tag: i64,
    pub depth: i64,
    pub a0: i64, pub a1: i64, pub a2: i64, pub a3: i64,
    pub a4: i64, pub a5: i64, pub a6: i64, pub a7: i64,
    pub a8: i64, pub a9: i64, pub a10: i64, pub a11: i64,
    pub a12: i64, pub a13: i64, pub a14: i64, pub a15: i64,
    pub b0: i64, pub b1: i64, pub b2: i64, pub b3: i64,
    pub b4: i64, pub b5: i64, pub b6: i64, pub b7: i64,
    pub b8: i64, pub b9: i64, pub b10: i64, pub b11: i64,
    pub b12: i64, pub b13: i64, pub b14: i64, pub b15: i64,
}

fn private_bump(x: i64) -> i64 {
    return x + 1
}

pub fn make_expr(d: i64, v: i64) -> BigExpr {
    return BigExpr {
        tag: v, depth: d,
        a0: v, a1: v+1, a2: v+2, a3: v+3, a4: v+4, a5: v+5, a6: v+6, a7: v+7,
        a8: v+8, a9: v+9, a10: v+10, a11: v+11, a12: v+12, a13: v+13, a14: v+14, a15: v+15,
        b0: d, b1: d+1, b2: d+2, b3: d+3, b4: d+4, b5: d+5, b6: d+6, b7: d+7,
        b8: d+8, b9: d+9, b10: d+10, b11: d+11, b12: d+12, b13: d+13, b14: d+14, b15: d+15,
    }
}

pub fn fold_step(e: BigExpr) -> BigExpr {
    let mut out = e
    out.tag = private_bump(out.tag)
    out.a0 = out.a0 + 2
    return out
}

pub fn transform_expr_up_infallible(deep: BigExpr, fold_fn: fn(BigExpr) -> BigExpr) -> BigExpr {
    let local_pad1 = make_expr(deep.depth, deep.tag + 10)
    let local_pad2 = make_expr(deep.depth, deep.tag + 20)
    let local_pad3 = make_expr(deep.depth, deep.tag + 30)
    let local_pad4 = make_expr(deep.depth, deep.tag + 40)
    if deep.depth <= 0 {
        let base = fold_fn(deep)
        let mut r = base
        r.b0 = private_bump(local_pad1.a0 + local_pad2.a0 + local_pad3.a0 + local_pad4.a0)
        return r
    }
    let mut next = deep
    next.depth = deep.depth - 1
    let child = transform_expr_up_infallible(next, fold_fn)
    let mut res = fold_fn(child)
    res.b1 = local_pad1.b0 + local_pad2.b1 + local_pad3.b2 + local_pad4.b3
    return res
}
"""


class Kov1796SyncHofAndAbiTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")
        self._tmpdir = tempfile.TemporaryDirectory(prefix="kova-kov1796-sync-hof-")
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name).resolve()
        self.env = dict(
            os.environ,
            KOVA_INSTALLED_ROOT=str(ROOT),
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_FRONTEND_CACHE="0",
            KOVA_NO_CACHE="1",
        )

    def _run(self, cmd, cwd=None, extra_env=None, timeout=90):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            cmd,
            cwd=str(cwd or self.tmp),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_indirect_fnptr_abi_under_sanitize_mem(self):
        fixture = ROOT / "tests" / "kov_1796_indirect_fnptr_abi_test.kova"
        res = self._run([str(KOVA), "run", "--sanitize=mem", str(fixture)], cwd=ROOT)
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        self.assertIn("kov_1796_indirect_fnptr_abi_test PASS", res.stdout)

    def test_large_struct_suspending_closure_callback_preserved(self):
        fixture = ROOT / "tests" / "conformance" / "coro_large_callback.kova"
        res = self._run([str(KOVA), "run", str(fixture)], cwd=ROOT)
        combined = res.stdout + "\n" + res.stderr
        self.assertEqual(res.returncode, 0, combined)

        # Mutable local callback initialized sync then reassigned to a suspending closure
        # (including via immutable alias) must NOT be falsely specialized as sync-only.
        reassigned = self.tmp / "mut_cb_reassigned_susp.kova"
        reassigned.write_text(
            'package mut_cb_reassigned_susp\n'
            'extern "C" fn keel_coro_yield()\n'
            'struct Request { words: [9]i64 }\n'
            'fn dispatch(cb: fn(Request) -> i64, r: Request) -> i64 { return cb(r) }\n'
            'fn main() -> i32 {\n'
            '    let bias: i64 = 2\n'
            '    let mut cb: send fn(Request) -> i64 = |item: Request| -> i64 { return item.words[0] }\n'
            '    cb = move |item: Request| -> i64 {\n'
            '        unsafe { keel_coro_yield() }\n'
            '        return item.words[0] + item.words[8] + bias\n'
            '    }\n'
            '    let alias = cb\n'
            '    let req = Request { words: [10, 0, 0, 0, 0, 0, 0, 0, 30] }\n'
            '    assert_eq(dispatch(cb, req), 42)\n'
            '    assert_eq(dispatch(alias, req), 42)\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )
        res_mut = self._run([str(KOVA), "run", str(reassigned)])
        self.assertEqual(res_mut.returncode, 0, res_mut.stdout + res_mut.stderr)

        # Explicitly typed `fn(...)` local bound to a sync closure is lowered with suspend ABI
        # when a suspending callback of the same signature exists, so it must NOT route to $eff_sync.
        typed_sync_local = self.tmp / "typed_sync_local_with_susp_peer.kova"
        typed_sync_local.write_text(
            'package typed_sync_local_with_susp_peer\n'
            'extern "C" fn keel_coro_yield()\n'
            'struct Big { a: [9]i64 }\n'
            'fn susp_fn(b: Big) -> i64 { unsafe { keel_coro_yield() }; return b.a[0] + b.a[8] + 100 }\n'
            'fn hof(cb: fn(Big) -> i64, b: Big) -> i64 { return cb(b) }\n'
            'fn main() -> i32 {\n'
            '    let b = Big { a: [10, 0, 0, 0, 0, 0, 0, 0, 30] }\n'
            '    assert_eq(hof(susp_fn, b), 140)\n'
            '    let bias: i64 = 7\n'
            '    let sync_cb: fn(Big) -> i64 = |x: Big| -> i64 { return x.a[0] + x.a[8] + bias }\n'
            '    assert_eq(hof(sync_cb, b), 47)\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )
        res_typed = self._run([str(KOVA), "run", str(typed_sync_local)])
        self.assertEqual(res_typed.returncode, 0, res_typed.stdout + res_typed.stderr)

        # Mutable HOF callback parameter overwritten inside HOF body (direct assign or mut helper)
        # must NEVER be specialized into $eff_sync.
        mut_param_hof = self.tmp / "mut_param_hof_reassigned.kova"
        mut_param_hof.write_text(
            'package mut_param_hof_reassigned\n'
            'extern "C" fn keel_coro_yield()\n'
            'struct Big { a: [9]i64 }\n'
            'fn susp_fn(b: Big) -> i64 { unsafe { keel_coro_yield() }; return b.a[0] + b.a[8] + 100 }\n'
            'fn sync_fn(b: Big) -> i64 { return b.a[0] + b.a[8] }\n'
            'fn get_susp() -> fn(Big) -> i64 { return susp_fn }\n'
            'fn overwrite(mut f: fn(Big) -> i64) { f = susp_fn }\n'
            'fn hof_direct(mut cb: fn(Big) -> i64, b: Big) -> i64 {\n'
            '    cb = get_susp()\n'
            '    return cb(b)\n'
            '}\n'
            'fn hof_helper(mut cb: fn(Big) -> i64, b: Big) -> i64 {\n'
            '    overwrite(mut cb)\n'
            '    return cb(b)\n'
            '}\n'
            'fn main() -> i32 {\n'
            '    let b = Big { a: [10, 0, 0, 0, 0, 0, 0, 0, 30] }\n'
            '    let mut direct: fn(Big) -> i64 = sync_fn\n'
            '    assert_eq(hof_direct(mut direct, b), 140)\n'
            '    let mut helper: fn(Big) -> i64 = sync_fn\n'
            '    assert_eq(hof_helper(mut helper, b), 140)\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )
        res_mparam = self._run([str(KOVA), "run", str(mut_param_hof)])
        self.assertEqual(res_mparam.returncode, 0, res_mparam.stdout + res_mparam.stderr)

        # Nested callable qualifiers (`@no_suspend` / `@pure`) coerced to supertype `fn(...)`
        # must share the same ABI-level suspend signature key across HIR and CBPIR.
        nested_qual = self.tmp / "nested_callable_qualifier_coercion.kova"
        nested_qual.write_text(
            'package nested_callable_qualifier_coercion\n'
            'extern "C" fn keel_coro_yield()\n'
            'struct Big { w: [9]i64 }\n'
            'fn sync_id(b: Big) -> i64 { return b.w[0] + b.w[8] + 1 }\n'
            'fn call_super(f: fn(Big) -> fn(Big) -> i64, b: Big) -> i64 { let g = f(b); return g(b) }\n'
            'fn call_sub(f: fn(Big) -> @no_suspend fn(Big) -> i64, b: Big) -> i64 { let g = f(b); return g(b) }\n'
            'fn main() -> i32 {\n'
            '    let b = Big { w: [10, 0, 0, 0, 0, 0, 0, 0, 31] }\n'
            '    let bias: i64 = 1\n'
            '    let cb: fn(Big) -> @no_suspend fn(Big) -> i64 = |x: Big| -> @no_suspend fn(Big) -> i64 {\n'
            '        unsafe { keel_coro_yield() }\n'
            '        let _ = x.w[0] + bias\n'
            '        return sync_id\n'
            '    }\n'
            '    assert_eq(call_sub(cb, b), 42)\n'
            '    assert_eq(call_super(cb, b), 42)\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )
        res_nqual = self._run([str(KOVA), "run", str(nested_qual)])
        self.assertEqual(res_nqual.returncode, 0, res_nqual.stdout + res_nqual.stderr)

    def test_sync_hof_recursion_zero_coro_frames_and_sanitize_mem(self):
        src = self.tmp / "sync_hof_main.kova"
        src.write_text(
            "package sync_hof_main\n"
            "import std.io.{println}\n"
            "import std.fmt.{fmt_i64}\n"
            + SYNC_REC_LIBRARY_BODY
            + """
fn main() -> i32 {
    let r50 = transform_expr_up_infallible(make_expr(50, 0), fold_step)
    let r100 = transform_expr_up_infallible(make_expr(100, 0), fold_step)
    let r250 = transform_expr_up_infallible(make_expr(250, 0), fold_step)
    assert_eq(r50.tag, 51)
    assert_eq(r100.tag, 101)
    assert_eq(r250.tag, 251)
    println("SYNC_HOF_MAIN=" + fmt_i64(r50.tag) + "," + fmt_i64(r100.tag) + "," + fmt_i64(r250.tag))
    return 0
}
""",
            encoding="utf-8",
        )
        exe = self.tmp / f"sync_hof_main{EXE}"
        counters = self.tmp / "sync_hof_main.counters.json"
        rb = self._run([str(KOVA), "build", str(src), "-o", str(exe)])
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        rr = self._run([str(exe)], extra_env={"KOVA_BENCH_COUNTERS_OUT": str(counters)})
        self.assertEqual(rr.returncode, 0, rr.stdout + rr.stderr)
        self.assertIn("SYNC_HOF_MAIN=51,101,251", rr.stdout)
        data = json.loads(counters.read_text(encoding="utf-8"))
        self.assertEqual(data["logical_counters"]["stackless_frame_bytes_peak"], 0, data)
        self.assertEqual(data["logical_counters"]["stackless_suspends"], 0, data)

        # Verify LLVM IR emits zero $sl_init coroutine entry for transform_expr_up_infallible.
        ir_res = self._run([str(KOVA), "check", str(src), "--emit-llvm"])
        self.assertEqual(ir_res.returncode, 0, ir_res.stdout + ir_res.stderr)
        self.assertNotIn("transform_expr_up_infallible$sl_init", ir_res.stdout)

        # Also verify under --sanitize=mem.
        rsan = self._run([str(KOVA), "run", "--sanitize=mem", str(src)])
        self.assertEqual(rsan.returncode, 0, rsan.stdout + rsan.stderr)
        self.assertIn("SYNC_HOF_MAIN=51,101,251", rsan.stdout)

    def test_unrelated_suspending_fn_same_arity_and_ret_does_not_coro_split_sync_hof(self):
        src = self.tmp / "sync_hof_distinct_param.kova"
        src.write_text(
            'package sync_hof_distinct_param\n'
            'import std.io.{println}\n'
            'import std.fmt.{fmt_i64}\n'
            'extern "C" fn keel_coro_yield()\n'
            + SYNC_REC_LIBRARY_BODY
            + """
fn async_other(x: i64) -> BigExpr {
    unsafe { keel_coro_yield() }
    return make_expr(0, x)
}

fn main() -> i32 {
    let g: fn(i64) -> BigExpr = async_other
    let _ = g(1)
    let r250 = transform_expr_up_infallible(make_expr(250, 0), fold_step)
    assert_eq(r250.tag, 251)
    println("DISTINCT_PARAM_TAG=" + fmt_i64(r250.tag))
    return 0
}
""",
            encoding="utf-8",
        )
        exe = self.tmp / f"sync_hof_distinct_param{EXE}"
        rb = self._run([str(KOVA), "build", str(src), "-o", str(exe)])
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        rr = self._run([str(exe)])
        self.assertEqual(rr.returncode, 0, rr.stdout + rr.stderr)
        self.assertIn("DISTINCT_PARAM_TAG=251", rr.stdout)
        ir_res = self._run([str(KOVA), "check", str(src), "--emit-llvm"])
        self.assertEqual(ir_res.returncode, 0, ir_res.stdout + ir_res.stderr)
        self.assertNotIn("transform_expr_up_infallible$sl_init", ir_res.stdout)

    def test_cross_package_unannotated_sync_hof_zero_coro_frames_and_preserves_async_and_e0971(self):
        proj = self.tmp / "xpkg_sync_hof"
        (proj / "libpkg").mkdir(parents=True)
        (proj / "mod.kova").write_text('Mod { name: "xpkg_sync_hof", version: "0.1.0" }\n', encoding="utf-8")
        (proj / "libpkg" / "expr.kova").write_text(
            "package libpkg\n" + SYNC_REC_LIBRARY_BODY,
            encoding="utf-8",
        )
        # 1. Pure sync caller at depth 50, 100, 250, and 1800 (would trap async frame budget if coro-split).
        main_sync = proj / "main.kova"
        main_sync.write_text(
            "package main\n"
            "import std.io.{println}\n"
            "import std.fmt.{fmt_i64}\n"
            "import libpkg.{BigExpr, make_expr, fold_step, transform_expr_up_infallible}\n"
            "fn main() -> i32 {\n"
            "    let r50 = transform_expr_up_infallible(make_expr(50, 0), fold_step)\n"
            "    let r100 = transform_expr_up_infallible(make_expr(100, 0), fold_step)\n"
            "    let r250 = transform_expr_up_infallible(make_expr(250, 0), fold_step)\n"
            "    let r1800 = transform_expr_up_infallible(make_expr(1800, 0), fold_step)\n"
            "    assert_eq(r50.tag, 51)\n"
            "    assert_eq(r100.tag, 101)\n"
            "    assert_eq(r250.tag, 251)\n"
            "    assert_eq(r1800.tag, 1801)\n"
            '    println("XPKG_SYNC=" + fmt_i64(r50.tag) + "," + fmt_i64(r100.tag) + "," + fmt_i64(r250.tag) + "," + fmt_i64(r1800.tag))\n'
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        exe = proj / f"xpkg_sync{EXE}"
        counters = proj / "xpkg_sync.counters.json"
        # At -O0 each Windows x64 call uses ~8 KiB for BigExpr copies and spills.
        # Keep all 1800 levels within Kova's 8 MiB native stack. The mixed case
        # below still exercises cross-package specialization at default -O0.
        build = [str(KOVA), "build", str(main_sync), "-o", str(exe)]
        if os.name == "nt":
            build.append("--opt=2")
        # Optimized builds need the full runtime to emit the counters below.
        rb = self._run(build, cwd=proj, extra_env={"KOVA_BENCH_BUILD": "1"})
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        rr = self._run([str(exe)], cwd=proj, extra_env={"KOVA_BENCH_COUNTERS_OUT": str(counters)})
        self.assertEqual(rr.returncode, 0, rr.stdout + rr.stderr)
        self.assertIn("XPKG_SYNC=51,101,251,1801", rr.stdout)
        data = json.loads(counters.read_text(encoding="utf-8"))
        self.assertEqual(data["logical_counters"]["stackless_frame_bytes_peak"], 0, data)
        self.assertEqual(data["logical_counters"]["stackless_suspends"], 0, data)

        # 2. Suspending callback caller to the SAME library function still works cleanly.
        main_async = proj / "main_async.kova"
        main_async.write_text(
            'package main\n'
            'import std.io.{println}\n'
            'import std.fmt.{fmt_i64}\n'
            'import libpkg.{BigExpr, make_expr, fold_step, transform_expr_up_infallible}\n'
            'extern "C" fn keel_coro_yield()\n'
            'fn async_fold(e: BigExpr) -> BigExpr {\n'
            '    unsafe { keel_coro_yield() }\n'
            '    return fold_step(e)\n'
            '}\n'
            'fn main() -> i32 {\n'
            '    let r5 = transform_expr_up_infallible(make_expr(5, 0), async_fold)\n'
            '    let r250 = transform_expr_up_infallible(make_expr(250, 0), fold_step)\n'
            '    assert_eq(r5.tag, 6)\n'
            '    assert_eq(r250.tag, 251)\n'
            '    println("XPKG_MIXED=" + fmt_i64(r5.tag) + "," + fmt_i64(r250.tag))\n'
            '    return 0\n'
            '}\n',
            encoding="utf-8",
        )
        exe_async = proj / f"xpkg_async{EXE}"
        rb_a = self._run([str(KOVA), "build", str(main_async), "-o", str(exe_async)], cwd=proj)
        self.assertEqual(rb_a.returncode, 0, rb_a.stdout + rb_a.stderr)
        rr_a = self._run([str(exe_async)], cwd=proj)
        self.assertEqual(rr_a.returncode, 0, rr_a.stdout + rr_a.stderr)
        self.assertIn("XPKG_MIXED=6,251", rr_a.stdout)

        # 3. Public effect contract preserved: `@no_suspend` caller calling unannotated library HOF
        #    MUST still be rejected with E0971.
        main_bad = proj / "main_bad_no_suspend.kova"
        main_bad.write_text(
            "package main\n"
            "import libpkg.{BigExpr, make_expr, fold_step, transform_expr_up_infallible}\n"
            "@no_suspend\n"
            "fn bad() -> i64 {\n"
            "    return transform_expr_up_infallible(make_expr(2, 0), fold_step).tag\n"
            "}\n"
            "fn main() -> i32 { return bad() as i32 }\n",
            encoding="utf-8",
        )
        rc_bad = self._run([str(KOVA), "check", str(main_bad)], cwd=proj)
        combined_bad = rc_bad.stdout + "\n" + rc_bad.stderr
        self.assertNotEqual(rc_bad.returncode, 0, combined_bad)
        self.assertIn("E0971", combined_bad)


if __name__ == "__main__":
    unittest.main()
