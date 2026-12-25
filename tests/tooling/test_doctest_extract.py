"""Regression tests for doctest extraction line-ending normalization."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXTRACT_PATH = ROOT / "tools" / "doc" / "doctest" / "extract.py"


def _load_extract_module():
    module_name = "_kova_doctest_extract"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, EXTRACT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


EXTRACT = _load_extract_module()
Location = EXTRACT.Location
Options = EXTRACT.Options
extract = EXTRACT.extract


def _mix_line_endings(text: str) -> str:
    """Replace LF endings in a cycle of CRLF, CR, and LF."""
    endings = ("\r\n", "\n", "\r")
    parts = text.split("\n")
    if len(parts) == 1:
        return text
    out: list[str] = []
    for index, part in enumerate(parts[:-1]):
        out.append(part)
        out.append(endings[index % len(endings)])
    out.append(parts[-1])
    return "".join(out)


class DoctestExtractLineEndingTests(unittest.TestCase):
    def assert_line_endings_equivalent(self, path: Path, lf_text: str):
        expected = list(extract(path, lf_text))
        variants = {
            "crlf": lf_text.replace("\n", "\r\n"),
            "cr": lf_text.replace("\n", "\r"),
            "mixed": _mix_line_endings(lf_text),
        }
        for label, variant in variants.items():
            with self.subTest(line_ending=label):
                actual = list(extract(path, variant))
                self.assertEqual(actual, expected)
                for example in actual:
                    for line in example.lines:
                        self.assertNotIn("\r", line.text)
        return expected

    def test_markdown_fence_normalizes_crlf_cr_and_mixed(self) -> None:
        path = Path("docs/guide.md")
        lf_text = "\n".join([
            "# Title",
            "",
            "@doctest(isolation=.process)",
            "  ```",
            "  # let hidden = 1",
            "    let msg = \"你好\"",
            "    assert(hidden == 1)",
            "  ```",
            "",
            "~~~compile_fail E0308",
            "let bad: i64 = \"oops\"",
            "~~~",
            "",
        ])
        examples = self.assert_line_endings_equivalent(path, lf_text)
        self.assertEqual(len(examples), 2)

        first, second = examples
        self.assertIsNone(first.error)
        self.assertEqual(first.options, Options(mode="run", expected=None, isolation="process"))
        self.assertEqual(
            [(line.text, line.location) for line in first.lines],
            [
                ("let hidden = 1", Location(path, 5, 5)),
                ('  let msg = "你好"', Location(path, 6, 3)),
                ("  assert(hidden == 1)", Location(path, 7, 3)),
            ],
        )
        self.assertEqual(first.location, Location(path, 5, 5))

        self.assertIsNone(second.error)
        self.assertEqual(second.options, Options(mode="compile_fail", expected="E0308", isolation="domain"))
        self.assertEqual(
            [(line.text, line.location) for line in second.lines],
            [('let bad: i64 = "oops"', Location(path, 11, 1))],
        )

    def test_kova_line_doc_comments_and_utf8_byte_columns(self) -> None:
        path = Path("std/sample.kova")
        # Leading multi-byte UTF-8 comment before `///` exercises UTF-8 byte column stability.
        lf_text = "\n".join([
            "//! ```no_run",
            "//! let mod_doc = 1",
            "//! ```",
            "",
            "/* 说明 */ /// ```@doctest",
            "/* 说明 */ ///   let x = 42",
            "/* 说明 */ /// ```",
            "pub fn demo() -> i64 { return 42 }",
            "",
            "/// ```should_panic",
            "/// assert(false)",
            "/// ```",
            "",
        ])
        examples = self.assert_line_endings_equivalent(path, lf_text)
        self.assertEqual(len(examples), 3)

        self.assertEqual(examples[0].options, Options(mode="no_run", expected=None, isolation="domain"))
        self.assertEqual(examples[0].lines[0].text, "let mod_doc = 1")
        self.assertEqual(examples[0].lines[0].location, Location(path, 2, 5))

        # "/* 说明 */ " is 3 + 6 + 4 = 13 UTF-8 bytes; "/// " is 4 bytes; "  " dedented is 2 bytes => col 1 + 13 + 4 + 2 = 20.
        expected_col = len("/* 说明 */ ///   ".encode("utf-8")) + 1
        self.assertEqual(examples[1].lines[0].text, "let x = 42")
        self.assertEqual(examples[1].lines[0].location, Location(path, 6, expected_col))
        self.assertEqual(examples[1].location, Location(path, 6, expected_col))

        self.assertEqual(examples[2].options, Options(mode="should_panic", expected=None, isolation="domain"))
        self.assertEqual(examples[2].lines[0].text, "assert(false)")
        self.assertEqual(examples[2].lines[0].location, Location(path, 11, 5))

    def test_kova_block_doc_comments_preserve_structure_and_locations(self) -> None:
        path = Path("std/block.kova")
        lf_text = "\n".join([
            "/**",
            " * ```@doctest",
            " * let value = 7",
            " * ```",
            " */",
            "pub fn seven() -> i64 { return 7 }",
            "",
        ])
        examples = self.assert_line_endings_equivalent(path, lf_text)
        self.assertEqual(len(examples), 1)
        self.assertIsNone(examples[0].error)
        self.assertEqual(examples[0].lines[0].text, "let value = 7")
        self.assertEqual(examples[0].lines[0].location, Location(path, 3, 4))

    def test_markdown_containers_and_comment_group_boundaries(self) -> None:
        md_path = Path("docs/containers.md")
        md_lf = "\n".join([
            "> - ```@doctest",
            ">   let quoted = 1",
            ">   ```",
            "",
        ])
        md_examples = self.assert_line_endings_equivalent(md_path, md_lf)
        self.assertEqual(len(md_examples), 1)
        self.assertIsNone(md_examples[0].error)
        self.assertEqual(md_examples[0].lines[0].text, "let quoted = 1")
        self.assertEqual(md_examples[0].lines[0].location, Location(md_path, 2, 5))

        kova_path = Path("std/groups.kova")
        kova_lf = "\n".join([
            "/// ```@doctest",
            "/// let first = 1",
            "",
            "/// ```",
            "",
        ])
        kova_examples = self.assert_line_endings_equivalent(kova_path, kova_lf)
        # Blank line breaks the `///` comment group, so the fence remains unclosed.
        self.assertEqual(len(kova_examples), 1)
        self.assertEqual(kova_examples[0].error, "unclosed doctest fence")
        self.assertEqual(kova_examples[0].lines[0].location, Location(kova_path, 2, 5))

    def test_unclosed_fences_and_option_diagnostics_across_line_endings(self) -> None:
        md_path = Path("docs/unclosed.md")
        md_unclosed = "\n".join([
            "```@doctest",
            "let open_md = 1",
        ])
        md_examples = self.assert_line_endings_equivalent(md_path, md_unclosed)
        self.assertEqual(len(md_examples), 1)
        self.assertEqual(md_examples[0].error, "unclosed doctest fence")
        self.assertEqual(md_examples[0].location, Location(md_path, 2, 1))

        kova_path = Path("std/unclosed.kova")
        kova_unclosed = "\n".join([
            "/// ```@doctest",
            "/// let open_kova = 2",
            "pub fn f() {}",
        ])
        kova_examples = self.assert_line_endings_equivalent(kova_path, kova_unclosed)
        self.assertEqual(len(kova_examples), 1)
        self.assertEqual(kova_examples[0].error, "unclosed doctest fence")
        self.assertEqual(kova_examples[0].location, Location(kova_path, 2, 5))

        bad_opt = "\n".join([
            "```compile_fail should_panic",
            "let conflict = 3",
            "```",
        ])
        bad_examples = self.assert_line_endings_equivalent(md_path, bad_opt)
        self.assertEqual(len(bad_examples), 1)
        self.assertEqual(bad_examples[0].error, "conflicting doctest modes: compile_fail, should_panic")

    def test_consecutive_cr_and_crlf_preserve_line_numbers(self) -> None:
        path = Path("docs/mixed_blank.md")
        # "\r" (line 1) + "\r\n" (line 2 blank) + "```@doctest\r\n" (line 3) + "let ok = 1\r" (line 4) + "```\n" (line 5)
        mixed = "\r\r\n```@doctest\r\nlet ok = 1\r```\n"
        lf_equiv = "\n\n```@doctest\nlet ok = 1\n```\n"
        actual = list(extract(path, mixed))
        expected = list(extract(path, lf_equiv))
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 1)
        self.assertIsNone(actual[0].error)
        self.assertEqual(actual[0].lines[0].text, "let ok = 1")
        self.assertEqual(actual[0].lines[0].location, Location(path, 4, 1))


if __name__ == "__main__":
    unittest.main()
