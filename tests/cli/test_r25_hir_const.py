"""CLI and direct-evaluator regressions for HIR integer constant evaluation."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


class HirConstEvalRegressionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to compiler binary: {KOVA}")
        self._tmpdir = tempfile.TemporaryDirectory(prefix="kova-r25-hir-const-")
        self.addCleanup(self._tmpdir.cleanup)
        self.tmp = Path(self._tmpdir.name).resolve()
        self.env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_FRONTEND_CACHE="0",
            KEEL_NO_CACHE="1",
        )

    def _write_src(self, name: str, content: str) -> Path:
        path = self.tmp / name
        path.write_text(content, encoding="utf-8")
        return path

    def _run_check(self, name: str, content: str, extra_args=None) -> subprocess.CompletedProcess:
        src = self._write_src(name, content)
        cmd = [str(KOVA), "check", str(src)]
        if extra_args:
            cmd.extend(extra_args)
        return subprocess.run(
            cmd,
            cwd=str(self.tmp),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=45,
        )

    def _assert_clean_diagnostic(self, res: subprocess.CompletedProcess, label: str):
        combined = res.stdout + "\n" + res.stderr
        self.assertGreater(
            res.returncode,
            0,
            f"[{label}] expected non-zero normal exit, got {res.returncode}\n{combined}",
        )
        self.assertLess(
            res.returncode,
            128,
            f"[{label}] process terminated by signal-like exit {res.returncode}\n{combined}",
        )
        self.assertNotIn("keel_trap", combined, f"[{label}] unexpected keel_trap\n{combined}")
        self.assertTrue(
            "E0202" in combined or "error" in combined.lower(),
            f"[{label}] expected normal diagnostic output\n{combined}",
        )

    def test_invalid_global_const_expressions_produce_diagnostics_without_trap(self):
        cases = [
            ("shl_64", "1 << 64"),
            ("shr_neg1", "1 >> -1"),
            ("add_overflow", "9223372036854775807 + 1"),
            ("sub_overflow", "(-9223372036854775807 - 1) - 1"),
            ("mul_overflow", "9223372036854775807 * 2"),
            ("div_min_neg1", "(-9223372036854775807 - 1) / -1"),
            ("neg_min", "-(-9223372036854775807 - 1)"),
            ("div_zero", "1 / 0"),
            ("rem_zero", "1 % 0"),
        ]
        for label, expr in cases:
            with self.subTest(case=label, expr=expr):
                src = (
                    "package app\n"
                    f"const BAD: i64 = {expr}\n"
                    "fn main() -> i64 { return BAD }\n"
                )
                res = self._run_check(f"bad_{label}.kova", src)
                self._assert_clean_diagnostic(res, label)
                combined = res.stdout + "\n" + res.stderr
                self.assertIn("E0202", combined, f"[{label}] expected E0202 diagnostic\n{combined}")
                self.assertNotIn("__kova_const_BAD", combined, f"[{label}] invalid const should not emit getter")

    def test_invalid_const_in_array_length_and_type_const_arg(self):
        arr_src = (
            "package app\n"
            "fn f(x: [i64; 1 << 64]) -> i64 { return 0 }\n"
            "fn main() -> i64 { return 0 }\n"
        )
        res_arr = self._run_check("bad_array_len.kova", arr_src)
        self._assert_clean_diagnostic(res_arr, "array_len")
        self.assertIn("E0202", res_arr.stdout + res_arr.stderr)

        targ_src = (
            "package app\n"
            "struct Buf[const N: usize] { x: i64 }\n"
            "fn f(b: Buf[9223372036854775807 + 1]) -> i64 { return b.x }\n"
            "fn main() -> i64 { return 0 }\n"
        )
        res_targ = self._run_check("bad_type_const_arg.kova", targ_src)
        self._assert_clean_diagnostic(res_targ, "type_const_arg")
        self.assertIn("E0202", res_targ.stdout + res_targ.stderr)

    def test_valid_boundaries_min_rem_neg1_and_const_references(self):
        src = (
            "package app\n"
            "const MAX_I64: i64 = 9223372036854775807\n"
            "const MIN_I64: i64 = -9223372036854775807 - 1\n"
            "const MIN_REM_NEG1: i64 = (-9223372036854775807 - 1) % -1\n"
            "const SHIFT_63: i64 = 1 << 63\n"
            "const BASE: i64 = 40\n"
            "const DERIVED: i64 = (BASE + 2) + MIN_REM_NEG1\n"
            "const LABEL: String = \"ok\"\n"
            "fn check_arr(a: [i64; 2 + 2]) -> i64 { return DERIVED }\n"
            "fn main() -> i64 {\n"
            "    if MAX_I64 > 0 && MIN_I64 < 0 && MIN_REM_NEG1 == 0 && SHIFT_63 == MIN_I64 {\n"
            "        return DERIVED\n"
            "    }\n"
            "    return 1\n"
            "}\n"
        )
        res = self._run_check("valid_boundaries.kova", src)
        self.assertEqual(
            res.returncode,
            0,
            f"valid boundary consts should check cleanly:\n{res.stdout}\n{res.stderr}",
        )

    def test_long_left_associative_binary_chain_bounded_without_crash(self):
        chain = " + ".join(["1"] * 400)
        src = (
            "package app\n"
            f"const LONG_SUM: i64 = {chain}\n"
            "fn main() -> i64 { return LONG_SUM }\n"
        )
        res = self._run_check("long_left_assoc.kova", src)
        self._assert_clean_diagnostic(res, "long_left_assoc")
        self.assertIn("E0202", res.stdout + res.stderr)

    def test_deep_unary_group_comptime_in_source_bounded_without_crash(self):
        cases = [
            ("deep_unary", "-" * 300 + "1"),
            ("deep_group", "(" * 300 + "1" + ")" * 300),
            ("deep_comptime", "comptime { " * 300 + "1" + " }" * 300),
        ]
        for label, expr in cases:
            with self.subTest(case=label):
                src = (
                    "package app\n"
                    f"const DEEP: i64 = {expr}\n"
                    "fn main() -> i64 { return DEEP }\n"
                )
                res = self._run_check(f"{label}.kova", src)
                self._assert_clean_diagnostic(res, label)

    def test_direct_evaluator_deep_ast_bypassing_parser(self):
        harness = self._write_src(
            "direct_eval_deep_ast.kova",
            """package direct_eval_test

import stage1.kinds.{TOK_PLUS, TOK_MINUS}
import stage1.kova_syntax_arena.{
    AstArena, AstSpan, AST_NONE,
    AST_EXPR_INT, AST_EXPR_GROUP, AST_EXPR_COMPTIME, AST_EXPR_UNARY, AST_EXPR_BINARY,
    syn_to_u32,
}
import stage1.kova_hir_pool.{HirTargetLayout}
import stage1.kova_hir_resolve_exports.{
    HirResolveContext,
    HIR_CONST_EVAL_OK,
    HIR_CONST_EVAL_INVALID,
    HIR_CONST_EVAL_MAX_DEPTH,
    hir_eval_const_int,
    hir_eval_const_int_checked,
}

fn span0() -> AstSpan {
    return AstSpan { tok_start: 1, tok_end: 2, file_id: 0, col: 1, line: 1 }
}

fn build_deep_unary(arena: AstArena, depth: i64) -> u32 {
    let sp = span0()
    let lit = arena.intern_str("1")
    let mut cur = arena.alloc_node(AST_EXPR_INT, 0, sp, lit, 0, 0, 0)
    let mut i: i64 = 0
    while i < depth {
        cur = arena.alloc_node(AST_EXPR_UNARY, 0, sp, syn_to_u32(TOK_MINUS), cur, 0, 0)
        i += 1
    }
    return cur
}

fn build_deep_group(arena: AstArena, depth: i64) -> u32 {
    let sp = span0()
    let lit = arena.intern_str("7")
    let mut cur = arena.alloc_node(AST_EXPR_INT, 0, sp, lit, 0, 0, 0)
    let mut i: i64 = 0
    while i < depth {
        cur = arena.alloc_node(AST_EXPR_GROUP, 0, sp, cur, 0, 0, 0)
        i += 1
    }
    return cur
}

fn build_deep_comptime(arena: AstArena, depth: i64) -> u32 {
    let sp = span0()
    let lit = arena.intern_str("9")
    let mut cur = arena.alloc_node(AST_EXPR_INT, 0, sp, lit, 0, 0, 0)
    let mut i: i64 = 0
    while i < depth {
        cur = arena.alloc_node(AST_EXPR_COMPTIME, 0, sp, cur, 0, 0, 0)
        i += 1
    }
    return cur
}

fn build_deep_left_binary(arena: AstArena, depth: i64) -> u32 {
    let sp = span0()
    let lit = arena.intern_str("1")
    let mut cur = arena.alloc_node(AST_EXPR_INT, 0, sp, lit, 0, 0, 0)
    let mut i: i64 = 0
    while i < depth {
        let rhs = arena.alloc_node(AST_EXPR_INT, 0, sp, lit, 0, 0, 0)
        cur = arena.alloc_node(AST_EXPR_BINARY, 0, sp, syn_to_u32(TOK_PLUS), cur, rhs, 0)
        i += 1
    }
    return cur
}

fn main() -> i64 {
    let arena = AstArena.new(0)
    defer arena.destroy()
    let ctx = HirResolveContext.new(HirTargetLayout.host_default())
    defer ctx.destroy()

    let over = HIR_CONST_EVAL_MAX_DEPTH + 64

    // Deep ASTs exceeding evaluator depth budget must return INVALID without stack overflow
    let u_bad = build_deep_unary(arena, over)
    if hir_eval_const_int_checked(arena, ctx, u_bad).status != HIR_CONST_EVAL_INVALID { return 10 }
    if let Some(_) = hir_eval_const_int(arena, ctx, u_bad) { return 11 }

    let g_bad = build_deep_group(arena, over)
    if hir_eval_const_int_checked(arena, ctx, g_bad).status != HIR_CONST_EVAL_INVALID { return 12 }
    if let Some(_) = hir_eval_const_int(arena, ctx, g_bad) { return 13 }

    let c_bad = build_deep_comptime(arena, over)
    if hir_eval_const_int_checked(arena, ctx, c_bad).status != HIR_CONST_EVAL_INVALID { return 14 }
    if let Some(_) = hir_eval_const_int(arena, ctx, c_bad) { return 15 }

    let b_bad = build_deep_left_binary(arena, over)
    if hir_eval_const_int_checked(arena, ctx, b_bad).status != HIR_CONST_EVAL_INVALID { return 16 }
    if let Some(_) = hir_eval_const_int(arena, ctx, b_bad) { return 17 }

    // Moderate deep ASTs within budget must fold accurately
    let u_ok = build_deep_unary(arena, 64)
    let u_res = hir_eval_const_int_checked(arena, ctx, u_ok)
    if u_res.status != HIR_CONST_EVAL_OK || u_res.value != 1 { return 20 }

    let g_ok = build_deep_group(arena, 64)
    let g_res = hir_eval_const_int_checked(arena, ctx, g_ok)
    if g_res.status != HIR_CONST_EVAL_OK || g_res.value != 7 { return 21 }

    let c_ok = build_deep_comptime(arena, 64)
    let c_res = hir_eval_const_int_checked(arena, ctx, c_ok)
    if c_res.status != HIR_CONST_EVAL_OK || c_res.value != 9 { return 22 }

    let b_ok = build_deep_left_binary(arena, 64)
    let b_res = hir_eval_const_int_checked(arena, ctx, b_ok)
    if b_res.status != HIR_CONST_EVAL_OK || b_res.value != 65 { return 23 }

    return 0
}
""",
        )
        out_bin = self.tmp / f"direct_eval_deep_ast{EXE}"
        build = subprocess.run(
            [str(KOVA), "build", str(harness), "-o", str(out_bin)],
            cwd=str(ROOT),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"failed to build direct evaluator harness:\n{build.stdout}\n{build.stderr}",
        )
        run = subprocess.run(
            [str(out_bin)],
            cwd=str(self.tmp),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            run.returncode,
            0,
            f"direct evaluator harness failed with code {run.returncode}:\n{run.stdout}\n{run.stderr}",
        )
        self.assertNotIn("keel_trap", run.stdout + "\n" + run.stderr)


if __name__ == "__main__":
    unittest.main()
