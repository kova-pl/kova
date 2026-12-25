"""Regression tests for formatter continuation layout, import sorting, and //! dividers."""

import os
from pathlib import Path
import subprocess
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


if __name__ == "__main__":
    unittest.main()
