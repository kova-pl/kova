"""Regression tests for formatter continuation layout, import sorting, and //! dividers."""

import os
from pathlib import Path
import statistics
import subprocess
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def _format_stdin(source: str) -> str:
    result = subprocess.run(
        [str(COMPILER), "fmt", "--stdin"],
        input=source.encode("utf-8"),
        capture_output=True,
        check=True,
        timeout=60,
    )
    return result.stdout.decode("utf-8")


def _measure_format_median(source: str, runs: int = 3) -> tuple[str, float]:
    payload = source.encode("utf-8")
    # Warm up once to amortize page cache and binary startup.
    warm = subprocess.run(
        [str(COMPILER), "fmt", "--stdin"],
        input=payload,
        capture_output=True,
        check=True,
        timeout=60,
    )
    output = warm.stdout.decode("utf-8")
    timings = []
    for _ in range(runs):
        t0 = time.perf_counter()
        subprocess.run(
            [str(COMPILER), "fmt", "--stdin"],
            input=payload,
            capture_output=True,
            check=True,
            timeout=60,
        )
        timings.append(time.perf_counter() - t0)
    return output, statistics.median(timings)


class FmtLayoutAndImportsRegressions(unittest.TestCase):
    def test_long_call_continuation_nested_args_and_trailing_comma(self):
        source = (
            "fn main() {\n"
            "    let a = compute_long_result(first_argument_alpha, second_argument_beta, third_argument_gamma, fourth_argument_delta)\n"
            "    let b = outer_call(inner_call(alpha_one, alpha_two, alpha_three), beta_one_long_name, gamma_two_long_name)\n"
            "    let c = single_item(\n"
            "        only_value\n"
            "    )\n"
            "}\n"
        )
        expected = (
            "fn main() {\n"
            "    let a = compute_long_result(\n"
            "        first_argument_alpha,\n"
            "        second_argument_beta,\n"
            "        third_argument_gamma,\n"
            "        fourth_argument_delta,\n"
            "    )\n"
            "    let b = outer_call(\n"
            "        inner_call(alpha_one, alpha_two, alpha_three),\n"
            "        beta_one_long_name,\n"
            "        gamma_two_long_name,\n"
            "    )\n"
            "    let c = single_item(\n"
            "        only_value\n"
            "    )\n"
            "}\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, expected)
        # Idempotent on second pass
        self.assertEqual(_format_stdin(first), expected)

    def test_inner_module_doc_comment_terminates_import_group(self):
        source = (
            "import b\n"
            "//! section doc\n"
            "import std.a\n"
        )
        expected = (
            "import b\n"
            "//! section doc\n"
            "import std.a\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, expected)
        self.assertEqual(_format_stdin(first), expected)

    def test_inner_module_doc_comment_splits_adjacent_groups_with_regular_comments(self):
        source = (
            "// note for b\n"
            "import pkg_b\n"
            "import std.z\n"
            "//! divider doc\n"
            "import pkg_c\n"
            "// note for a\n"
            "import std.a\n"
        )
        expected = (
            "import std.z\n"
            "\n"
            "// note for b\n"
            "import pkg_b\n"
            "//! divider doc\n"
            "// note for a\n"
            "import std.a\n"
            "\n"
            "import pkg_c\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, expected)
        self.assertEqual(_format_stdin(first), expected)

    def test_stable_merge_sort_and_dispersed_import_groups(self):
        source = (
            "// first dup note\n"
            "import pkg_dup\n"
            "import pkg_c\n"
            "// second dup note\n"
            "import pkg_dup\n"
            "import std.b\n"
            "import std.a\n"
            "const X: i64 = 1\n"
            "// trailing group note\n"
            "import pkg_y\n"
            "import pkg_x\n"
        )
        expected = (
            "import std.a\n"
            "import std.b\n"
            "\n"
            "import pkg_c\n"
            "// first dup note\n"
            "// second dup note\n"
            "import pkg_dup\n"
            "const X: i64 = 1\n"
            "import pkg_x\n"
            "// trailing group note\n"
            "import pkg_y\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, expected)
        self.assertEqual(_format_stdin(first), expected)


    def test_fmt_layout_scaling_curve_near_linear(self):
        def _make_layout_source(count: int) -> str:
            lines = ["fn main() {"]
            for i in range(count):
                lines.append(
                    f"    let v_{i} = compute_long_result("
                    f"first_argument_alpha_{i}, second_argument_beta_{i}, "
                    f"third_argument_gamma_{i}, fourth_argument_delta_{i})"
                )
            lines.append("}")
            return "\n".join(lines) + "\n"

        out_n, t_n = _measure_format_median(_make_layout_source(500))
        out_4n, t_4n = _measure_format_median(_make_layout_source(2000))
        self.assertIn("fourth_argument_delta_499,", out_n)
        self.assertIn("fourth_argument_delta_1999,", out_4n)
        ratio = t_4n / max(t_n, 1e-6)
        # Linear O(N) scaling yields ~3-4x for 4x input; O(N^2) yields ~16x.
        self.assertLess(
            ratio,
            10.0,
            f"fmt_layout 4N/N growth ratio regressed toward quadratic: N=500 ({t_n:.4f}s), 4N=2000 ({t_4n:.4f}s), ratio={ratio:.2f}x",
        )

    def test_fmt_sort_imports_scaling_curve_near_linear(self):
        def _make_single_group_imports(count: int) -> str:
            lines = [
                ("import std.m_" if i % 2 == 0 else "import pkg_") + f"{i:05d}"
                for i in range(count - 1, -1, -1)
            ]
            lines.append("fn main() -> i64 { return 0 }")
            return "\n".join(lines) + "\n"

        def _make_dispersed_groups(count: int) -> str:
            lines = []
            for i in range(count):
                lines.append(f"import pkg_b_{i:05d}")
                lines.append(f"import std.a_{i:05d}")
                lines.append(f"const C_{i}: i64 = {i}")
            return "\n".join(lines) + "\n"

        out_s_n, t_s_n = _measure_format_median(_make_single_group_imports(500))
        out_s_4n, t_s_4n = _measure_format_median(_make_single_group_imports(2000))
        self.assertTrue(out_s_n.startswith("import std.m_00000\n"))
        self.assertTrue(out_s_4n.startswith("import std.m_00000\n"))
        ratio_single = t_s_4n / max(t_s_n, 1e-6)
        self.assertLess(
            ratio_single,
            10.0,
            f"fmt_sort_imports (single group) 4N/N ratio regressed: N=500 ({t_s_n:.4f}s), 4N=2000 ({t_s_4n:.4f}s), ratio={ratio_single:.2f}x",
        )

        out_d_n, t_d_n = _measure_format_median(_make_dispersed_groups(400))
        out_d_4n, t_d_4n = _measure_format_median(_make_dispersed_groups(1600))
        self.assertTrue(out_d_n.startswith("import std.a_00000\n"))
        self.assertTrue(out_d_4n.startswith("import std.a_00000\n"))
        ratio_dispersed = t_d_4n / max(t_d_n, 1e-6)
        self.assertLess(
            ratio_dispersed,
            10.0,
            f"fmt_sort_imports (dispersed groups) 4N/N ratio regressed: N=400 ({t_d_n:.4f}s), 4N=1600 ({t_d_4n:.4f}s), ratio={ratio_dispersed:.2f}x",
        )


if __name__ == "__main__":
    unittest.main()
