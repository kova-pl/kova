"""Regression tests for iterative expression chain depth limits (E0101).

Verifies that 20,000-level iterative binary, unary, postfix, and `else if`
chains—as well as combined single-expression chains, nested parenthesized
iterative amplification chains, delimited chains at critical depth, and
exact MAX_EXPR_DEPTH boundaries—are bounded in `compiler/kova_syntax_expr.kova`,
returning a single clean E0101 diagnostic with zero cascading syntax errors
instead of constructing unbounded ASTs that overflow the stack in downstream
HIR/borrow/PIR passes.

Run with:
    python3 -m pytest tests/tooling/test_iterative_expr_depth.py
"""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SYNTAX_EXPR_PATH = ROOT / "compiler" / "kova_syntax_expr.kova"
MAX_EXPR_DEPTH = 256
CHAIN_DEPTH = 20_000


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_kova_binary() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN") or os.environ.get("KOVA")
    if env_bin:
        candidate = Path(env_bin).resolve()
        if _is_executable_file(candidate):
            return candidate
    build_dir = os.environ.get("BUILD_DIR")
    if build_dir:
        base = Path(build_dir).resolve()
        for name in ("kova", "kova.exe"):
            candidate = base / name
            if _is_executable_file(candidate):
                return candidate
    for rel in ("build/kova", "build/kova.exe"):
        candidate = (ROOT / rel).resolve()
        if _is_executable_file(candidate):
            return candidate
    build_root = ROOT / "build"
    if build_root.is_dir():
        for pattern in ("*/kova", "*/kova.exe"):
            for candidate in sorted(build_root.glob(pattern)):
                resolved = candidate.resolve()
                if _is_executable_file(resolved):
                    return resolved
    return None


def _extract_fn_body(source: str, fn_header: str) -> str:
    idx = source.find(fn_header)
    if idx == -1:
        raise AssertionError(f"function header not found: {fn_header}")
    next_fn = re.search(r"\n(?:pub )?fn ", source[idx + len(fn_header):])
    if next_fn:
        return source[idx:idx + len(fn_header) + next_fn.start()]
    return source[idx:]


class IterativeExprDepthSourceContractTest(unittest.TestCase):
    """Static source checks ensuring all iterative expr loops enforce MAX_EXPR_DEPTH."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = SYNTAX_EXPR_PATH.read_text(encoding="utf-8")

    def test_parse_expr_preserves_public_abi_and_bounds_pratt_height(self) -> None:
        pub_body = _extract_fn_body(self.source, "pub fn parse_expr(")
        self.assertIn("parse_expr_with_height(", pub_body)

        body = _extract_fn_body(self.source, "fn parse_expr_with_height(")
        self.assertIn("p.enter_expr()", body)
        self.assertIn("lhs_height", body)
        self.assertIn("MAX_EXPR_DEPTH", body)
        self.assertIn("EXPR_HEIGHT_OVERFLOW", body)
        self.assertIn("depth_exceeded", body)
        self.assertIn("leave_expr_n(p, entered)", body)
        self.assertIn("AST_ERROR_EXPR", body)

    def test_parse_prefix_and_postfix_bounds_height_and_tracks_last_kind(self) -> None:
        body = _extract_fn_body(self.source, "fn parse_prefix_and_postfix(")
        self.assertIn("MAX_EXPR_DEPTH", body)
        self.assertIn("EXPR_HEIGHT_OVERFLOW", body)
        self.assertIn("depth_exceeded", body)
        self.assertIn("leave_expr_n(p, entered)", body)
        self.assertIn("last_kind", body)
        self.assertIn("is_struct_lit_target_kind(last_kind)", body)
        self.assertIn("skip_balanced_until(", body)
        self.assertIn("AST_ERROR_EXPR", body)

    def test_parse_if_expr_bounds_else_if_branches_and_subtree_height(self) -> None:
        body = _extract_fn_body(self.source, "fn parse_if_expr(")
        self.assertIn("MAX_EXPR_DEPTH", body)
        self.assertIn("E0101", body)
        self.assertIn("EXPR_HEIGHT_OVERFLOW", body)
        self.assertIn("max_branch_depth", body)
        self.assertIn("depth_exceeded", body)
        self.assertIn("leave_expr_n(p, entered)", body)
        self.assertIn("skip_balanced_until(", body)
        self.assertIn("AST_ERROR_EXPR", body)

    def test_balanced_skip_helper_is_non_recursive(self) -> None:
        body = _extract_fn_body(self.source, "fn skip_balanced_until(")
        self.assertNotIn("skip_balanced_until(", body[len("fn skip_balanced_until("):])
        self.assertIn("TOK_LPAREN", body)
        self.assertIn("TOK_LBRACKET", body)
        self.assertIn("TOK_LBRACE", body)


class IterativeExprDepthEndToEndTest(unittest.TestCase):
    """End-to-end `kova check` tests for iterative expression depth enforcement."""

    def _run_kova_check(self, source: str, filename: str) -> subprocess.CompletedProcess[str]:
        kova = resolve_kova_binary()
        if kova is None:
            self.skipTest("build/kova compiler binary not found; set KOVA_BIN or build ./build/kova")
        with tempfile.TemporaryDirectory() as tmp:
            src_path = Path(tmp) / filename
            src_path.write_text(source, encoding="utf-8")
            env = dict(
                os.environ,
                KOVA_SOURCE_ROOT=str(ROOT),
                KOVA_INSTALLED_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
                KOVA_FRONTEND_CACHE="0",
                KOVA_CGU_CACHE="0",
                KOVA_GLOBAL_CACHE_DIR=str(Path(tmp) / "cache"),
            )
            return subprocess.run(
                [str(kova), "check", str(src_path)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )

    def _assert_bounded_depth_diagnostic(
        self,
        source: str,
        filename: str,
        *,
        expect_trailing_type_error: bool = False,
    ) -> None:
        result = self._run_kova_check(source, filename)
        output = result.stdout + "\n" + result.stderr
        self.assertGreater(
            result.returncode,
            0,
            f"expected non-zero diagnostic exit (not crash/signal {result.returncode}):\n{output}",
        )
        self.assertLess(
            result.returncode,
            128,
            f"compiler crashed with signal-like exit code {result.returncode}:\n{output}",
        )
        self.assertEqual(
            output.count("expression nesting exceeds maximum depth"),
            1,
            f"expected exactly 1 depth-limit message (no cascading duplicates):\n{output}",
        )
        self.assertEqual(
            output.count("E0101"),
            1,
            f"expected exactly 1 E0101 syntax diagnostic (no cascading desync errors):\n{output}",
        )
        if expect_trailing_type_error:
            self.assertIn(
                "E0202",
                output,
                f"expected trailing function to be parsed and type-checked (E0202):\n{output}",
            )

    def test_20000_binary_left_assoc_chain_emits_e0101(self) -> None:
        src = (
            "fn deep_bin_left() -> i64 {\n"
            f"    return 1{' + 1' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "deep_bin_left.kova")

    def test_20000_binary_right_assoc_chain_emits_e0101(self) -> None:
        src = (
            "fn deep_bin_right(a: Option[i64]) -> i64 {\n"
            f"    return a{' ?? a' * (CHAIN_DEPTH - 1)} ?? 0\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "deep_bin_right.kova")

    def test_20000_unary_chain_emits_e0101(self) -> None:
        src = (
            "fn deep_unary() -> i64 {\n"
            f"    return {'-' * CHAIN_DEPTH}1\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "deep_unary.kova")

    def test_20000_postfix_chain_emits_e0101(self) -> None:
        src = (
            "struct Node { next: i64 }\n"
            "fn deep_postfix(x: Node) -> i64 {\n"
            f"    return x{'.next' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "deep_postfix.kova")

    def test_20000_else_if_chain_emits_e0101(self) -> None:
        branches = " else if c { 1 }" * CHAIN_DEPTH
        src = (
            "fn deep_else_if(c: bool) -> i64 {\n"
            f"    return if c {{ 0 }}{branches} else {{ 2 }}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "deep_else_if.kova")

    def test_combined_zero_paren_iterative_chains_emit_single_e0101(self) -> None:
        unary_plus_bin = (
            "fn combo_unary_bin() -> i64 {\n"
            f"    return {'-' * (MAX_EXPR_DEPTH - 1)}1 + 1\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(unary_plus_bin, "combo_unary_bin.kova")

        if_post_bin = (
            "fn combo_if_post_bin(c: bool) -> i64 {\n"
            f"    return if c {{ 0 }}{' else if c { 1 }' * 200} else {{ 2 }}"
            f"{' as i64' * 60}{' + 1' * 60}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(if_post_bin, "combo_if_post_bin.kova")

        branch_hint = (
            "fn combo_likely() -> i64 {\n"
            f"    return @likely(1{' + 1' * (MAX_EXPR_DEPTH - 1)})\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(branch_hint, "combo_likely.kova")

    def test_nested_paren_iterative_amplification_emits_single_e0101(self) -> None:
        # 250 nested parenthesized layers with 40 postfix casts + 40 binary adds per layer
        # (>20,000 total AST nodes if unbounded, all valid i64).
        expr = "1"
        for _ in range(250):
            expr = f"({expr}{' as i64' * 40}){' + 1' * 40}"
        src = (
            "fn nested_amp() -> i64 {\n"
            f"    return {expr}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(src, "nested_amp.kova")

    def test_20000_delimited_chains_recover_without_cascading_errors(self) -> None:
        bin_paren = (
            "fn deep_bin_paren() -> i64 {\n"
            f"    return 1{' + (1)' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(bin_paren, "deep_bin_paren.kova")

        call_chain = (
            "fn deep_call(f: i64) -> i64 {\n"
            f"    return f{'(1 + 1)' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(call_chain, "deep_call.kova")

        index_chain = (
            "fn deep_index(a: i64) -> i64 {\n"
            f"    return a{'[0 + 0]' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(index_chain, "deep_index.kova")

        elseif_paren = (
            "fn deep_elseif_paren(c: bool) -> i64 {\n"
            f"    return if (c) {{ 0 }}{' else if (c) { 1 }' * CHAIN_DEPTH} else {{ 2 }}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(elseif_paren, "deep_elseif_paren.kova")

    def test_overflowed_postfix_struct_lit_disambiguation(self) -> None:
        struct_lit_after_overflow = (
            "struct Foo { next: i64 }\n"
            "fn deep_postfix_struct_lit(f: i64) -> i64 {\n"
            f"    return f{'()' * 300}.Foo {{ next: 1 }}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(
            struct_lit_after_overflow,
            "deep_postfix_struct_lit.kova",
        )

        block_after_overflow_call = (
            "fn deep_postfix_if_block(x: i64) -> i64 {\n"
            f"    return if x{'.a' * 300}.f() {{ 1 }} else {{ 2 }}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(
            block_after_overflow_call,
            "deep_postfix_if_block.kova",
        )

    def test_trailing_function_is_typechecked_after_depth_overflow(self) -> None:
        src = (
            "fn deep_bin_left() -> i64 {\n"
            f"    return 1{' + (1)' * CHAIN_DEPTH}\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
            "fn trailing_type_probe() -> i64 { return true }\n"
        )
        self._assert_bounded_depth_diagnostic(
            src,
            "trailing_typecheck.kova",
            expect_trailing_type_error=True,
        )

    def test_exact_max_expr_depth_boundaries(self) -> None:
        # Deep chains well within MAX_EXPR_DEPTH (256) pass full `kova check`
        # without tripping downstream HIR/borrow stack budgets.
        safe_ok = 128
        ok_src = (
            "fn bin_deep_ok() -> i64 {\n"
            f"    return 1{' + 1' * safe_ok}\n"
            "}\n"
            "fn rbin_deep_ok(a: Option[i64]) -> i64 {\n"
            f"    return a{' ?? a' * (safe_ok - 1)} ?? 0\n"
            "}\n"
            "fn unary_deep_ok() -> i64 {\n"
            f"    return {'-' * safe_ok}1\n"
            "}\n"
            "fn postfix_deep_ok(x: i64) -> i64 {\n"
            f"    return x{' as i64' * safe_ok}\n"
            "}\n"
            "fn else_if_deep_ok(c: bool) -> i64 {\n"
            f"    return if c {{ 0 }}{' else if c { 1 }' * (safe_ok - 1)} else {{ 2 }}\n"
            "}\n"
            "fn combo_deep_ok(x: i64) -> i64 {\n"
            f"    return {'-' * (safe_ok // 2)}x{' as i64' * (safe_ok // 2 - 1)} + 1\n"
            "}\n"
        )
        result = self._run_kova_check(ok_src, "boundary_max_ok.kova")
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

        # Exactly MAX_EXPR_DEPTH operators (subtree height == MAX_EXPR_DEPTH + 1 == 257) emit E0101.
        over_cases = [
            (
                "boundary_bin_over.kova",
                f"fn f() -> i64 {{ return 1{' + 1' * MAX_EXPR_DEPTH} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "boundary_rbin_over.kova",
                f"fn f(a: Option[i64]) -> i64 {{ return a{' ?? a' * (MAX_EXPR_DEPTH - 1)} ?? 0 }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "boundary_unary_over.kova",
                f"fn f() -> i64 {{ return {'-' * MAX_EXPR_DEPTH}1 }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "boundary_postfix_over.kova",
                f"fn f(x: i64) -> i64 {{ return x{' as i64' * MAX_EXPR_DEPTH} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "boundary_elseif_over.kova",
                f"fn f(c: bool) -> i64 {{ return if c {{ 0 }}{' else if c { 1 }' * (MAX_EXPR_DEPTH - 1)} else {{ 2 }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
        ]
        for fname, src in over_cases:
            with self.subTest(case=fname):
                self._assert_bounded_depth_diagnostic(src, fname)

    def test_within_limit_iterative_chains_still_pass(self) -> None:
        src = (
            "struct Boxed { val: i64 }\n"
            "fn bin_ok() -> i64 {\n"
            f"    return 1{' + 1' * 32}\n"
            "}\n"
            "fn unary_ok() -> i64 {\n"
            f"    return {'-' * 32}1\n"
            "}\n"
            "fn else_if_ok(c: bool) -> i64 {\n"
            f"    return if c {{ 0 }}{' else if c { 1 }' * 32} else {{ 2 }}\n"
            "}\n"
            "fn postfix_ok(b: Boxed) -> i64 {\n"
            "    return b.val\n"
            "}\n"
        )
        result = self._run_kova_check(src, "within_limit.kova")
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_match_return_shorthand_depth_limit_and_valid(self) -> None:
        ok_src = (
            "fn match_ret_ok(x: i64) -> i64 {\n"
            "    match x {\n"
            f"        0 => return 1{' + 1' * 32},\n"
            "        _ => return 0,\n"
            "    }\n"
            "}\n"
        )
        result = self._run_kova_check(ok_src, "match_ret_ok.kova")
        self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

        over_src = (
            "fn match_ret_over(x: i64) -> i64 {\n"
            "    match x {\n"
            f"        0 => return 1{' + 1' * CHAIN_DEPTH},\n"
            "        _ => return 0,\n"
            "    }\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(over_src, "match_ret_over.kova")

        boundary_src = (
            "fn match_ret_boundary(x: i64) -> i64 {\n"
            "    match x {\n"
            f"        0 => return 1{' + 1' * (MAX_EXPR_DEPTH - 2)},\n"
            "        _ => return 0,\n"
            "    }\n"
            "}\n"
            "fn trailing_ok() -> i64 { return 42 }\n"
        )
        self._assert_bounded_depth_diagnostic(boundary_src, "match_ret_boundary.kova")

    def test_compound_atom_exact_boundary_never_silences_e0101(self) -> None:
        # Child height 255 (1 + 254 binary ops) wrapped in compound atoms must not
        # collide with EXPR_HEIGHT_OVERFLOW and silently emit AST_ERROR_EXPR with rc=0.
        deep_254 = f"1{' + 1' * (MAX_EXPR_DEPTH - 2)}"
        cases = [
            (
                "compound_struct_field.kova",
                "struct S { x: i64 }\n"
                f"fn f() -> S {{ return S {{ x: {deep_254} }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "compound_struct_spread.kova",
                "struct S { x: i64 }\n"
                f"fn f() -> S {{ return S {{ ..({deep_254}) }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "compound_template.kova",
                f'fn f() -> String {{ return f"{{{deep_254}}}" }}\n'
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "compound_select_body.kova",
                f"fn f() -> i64 {{ return select {{ canceled => {deep_254} }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "compound_select_arg.kova",
                f"fn f(ch: i64) -> i64 {{ return select {{ send(ch, {deep_254}) => 0 }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "compound_with_binding.kova",
                f"fn f() -> i64 {{ return with (a: {deep_254}) {{ 0 }} }}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
        ]
        for fname, src in cases:
            with self.subTest(case=fname):
                self._assert_bounded_depth_diagnostic(src, fname)

    def test_multiline_recovery_does_not_break_on_contextual_or_expr_keywords(self) -> None:
        cases = [
            (
                "multiline_comptime_paren.kova",
                "fn f() -> i64 {\n"
                f"    return (1{' + 1' * 300}) + (\n"
                "        comptime 1 + 2\n"
                "    )\n"
                "}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "multiline_test_ident_arg.kova",
                "fn foo(x: i64) -> i64 { return x }\n"
                "fn f(test: i64) -> i64 {\n"
                f"    return (1{' + 1' * 300}) + foo(\n"
                "        test\n"
                "    )\n"
                "}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "multiline_struct_test_field.kova",
                "struct Foo { test: i64 }\n"
                "fn f(x: i64) -> i64 {\n"
                f"    return x{'()' * 300}.Foo {{\n"
                "        test: 1,\n"
                "    }\n"
                "}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
            (
                "multiline_else_if_let.kova",
                "fn f(c: bool, opt: Option[i64]) -> i64 {\n"
                f"    return if c {{ 0 }}{' else if c { 1 }' * 300} else if\n"
                "        let Some(v) = opt { v } else { 0 }\n"
                "}\n"
                "fn trailing_ok() -> i64 { return 42 }\n",
            ),
        ]
        for fname, src in cases:
            with self.subTest(case=fname):
                self._assert_bounded_depth_diagnostic(src, fname)

        # Unclosed bracket with overflowing expression still syncs at a real newline decl.
        unclosed_src = (
            f"fn bad() -> i64 {{ let a = [1{' + 1' * 300}\n"
            "pub fn trailing_type_probe() -> i64 { return true }\n"
        )
        res = self._run_kova_check(unclosed_src, "unclosed_bracket_decl_sync.kova")
        out = res.stdout + "\n" + res.stderr
        self.assertGreater(res.returncode, 0, out)
        self.assertLess(res.returncode, 128, out)
        self.assertEqual(out.count("expression nesting exceeds maximum depth"), 1, out)
        self.assertIn("E0202", out, f"expected trailing decl to parse and type-check:\n{out}")


if __name__ == "__main__":
    unittest.main()
