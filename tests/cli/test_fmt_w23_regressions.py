"""Regression tests for formatter integer suffixes, multiline strings, template depth, and range spacing."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def _run_fmt_stdin(source: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(COMPILER), "fmt", "--stdin"],
        input=source.encode("utf-8"),
        capture_output=True,
        check=False,
        timeout=60,
    )


def _format_stdin(source: str) -> str:
    result = _run_fmt_stdin(source)
    if result.returncode != 0:
        raise AssertionError(
            f"kova fmt --stdin failed (rc={result.returncode}): {result.stderr.decode('utf-8', errors='replace')}"
        )
    return result.stdout.decode("utf-8")


class FmtW23Regressions(unittest.TestCase):
    def test_integer_suffixes_and_radix_literals_exact_and_check_clean(self):
        source = (
            "package main\n"
            "\n"
            "fn add_u32(a: u32, b: u32) -> u32 {\n"
            "    return a + b\n"
            "}\n"
            "\n"
            "fn main() -> void {\n"
            "    let a = add_u32(10u32, 0xffu32)\n"
            "    let b: u8 = 0xffu8\n"
            "    let c: u8 = 0x1eu8\n"
            "    let d: u8 = 0b1010u8\n"
            "    let e: i32 = 0o77i32\n"
            "    let f: i64 = 1_000i64\n"
            "    let g: f64 = 1.5e-3\n"
            "    let h: i64 = 0xDEAD\n"
            "    let i: usize = 10usize\n"
            "    let j: isize = 10isize\n"
            "    let _ = (a, b, c, d, e, f, g, h, i, j)\n"
            "}\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, source)
        self.assertEqual(_format_stdin(first), source)

        with tempfile.TemporaryDirectory(prefix="kova-fmt-suffix-") as tmp:
            src_path = Path(tmp) / "main.kova"
            src_path.write_text(first, encoding="utf-8")
            check = subprocess.run(
                [str(COMPILER), "check", "--format=json", str(src_path)],
                capture_output=True,
                check=False,
                timeout=60,
            )
            self.assertEqual(
                check.returncode,
                0,
                f"kova check failed after fmt: {check.stdout.decode('utf-8', errors='replace')} {check.stderr.decode('utf-8', errors='replace')}",
            )
            payload = json.loads(check.stdout.decode("utf-8"))
            self.assertEqual(payload.get("diagnostics", []), [])

    def test_triple_quoted_strings_exact_and_unterminated_error(self):
        source = (
            "package main\n"
            "\n"
            "fn main() -> void {\n"
            '    let single: String = """hello"""\n'
            '    let empty: String = """"""\n'
            '    let in_tpl: String = f"{("""inner""")}"\n'
            '    let multi: String = """\n'
            "line1\n"
            '"quoted" \\\n'
            '"""\n'
            "    let _ = (single, empty, in_tpl, multi)\n"
            "}\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, source)
        self.assertEqual(_format_stdin(first), source)

        unterminated = 'package main\nfn main() -> void {\n    let s = """abc\n}\n'
        res = _run_fmt_stdin(unterminated)
        self.assertEqual(res.returncode, 2)
        self.assertIn("unterminated string literal", res.stderr.decode("utf-8", errors="replace"))

    def test_multiline_string_isolates_import_sorting(self):
        source = (
            "package main\n"
            "\n"
            "import pkg_b\n"
            "import std.a\n"
            "\n"
            "fn main() -> void {\n"
            '    let fixture: String = """\n'
            "import z\n"
            "import std.a\n"
            '"""\n'
            "    let _ = fixture\n"
            "}\n"
        )
        expected = (
            "package main\n"
            "\n"
            "import std.a\n"
            "\n"
            "import pkg_b\n"
            "\n"
            "fn main() -> void {\n"
            '    let fixture: String = """\n'
            "import z\n"
            "import std.a\n"
            '"""\n'
            "    let _ = fixture\n"
            "}\n"
        )
        first = _format_stdin(source)
        self.assertEqual(first, expected)
        self.assertEqual(_format_stdin(first), expected)

    def test_multiline_string_comment_like_closing_line_not_stolen_by_imports(self):
        cases = [
            (
                "line_comment_prefix",
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '// closing line """\n'
                    "import std.text\n"
                    "import std.io\n"
                ),
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '// closing line """\n'
                    "import std.io\n"
                    "import std.text\n"
                ),
            ),
            (
                "block_comment_prefix",
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '/* closing line """\n'
                    "import std.text\n"
                    "import std.io\n"
                ),
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '/* closing line """\n'
                    "import std.io\n"
                    "import std.text\n"
                ),
            ),
            (
                "line_comment_prefix_then_multiline_block_comment",
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '// closing """ /*\n'
                    "trailing comment\n"
                    "*/\n"
                    "import std.text\n"
                    "import std.io\n"
                ),
                (
                    "package main\n"
                    "\n"
                    'const S: String = """\n'
                    '// closing """ /*\n'
                    "trailing comment\n"
                    "*/\n"
                    "import std.io\n"
                    "import std.text\n"
                ),
            ),
        ]
        for name, source, expected in cases:
            with self.subTest(case=name):
                first = _format_stdin(source)
                self.assertEqual(first, expected)
                self.assertEqual(_format_stdin(first), expected)

                with tempfile.TemporaryDirectory(prefix=f"kova-fmt-ml-{name}-") as tmp:
                    src_path = Path(tmp) / "main.kova"
                    src_path.write_text(first, encoding="utf-8")
                    check = subprocess.run(
                        [str(COMPILER), "check", "--format=json", str(src_path)],
                        capture_output=True,
                        check=False,
                        timeout=60,
                    )
                    self.assertEqual(
                        check.returncode,
                        0,
                        f"kova check failed after fmt ({name}): {check.stdout.decode('utf-8', errors='replace')} {check.stderr.decode('utf-8', errors='replace')}",
                    )
                    payload = json.loads(check.stdout.decode("utf-8"))
                    self.assertEqual(payload.get("diagnostics", []), [])

    def test_template_nesting_depth_limit(self):
        def _nested_template(depth: int) -> str:
            expr = 'f"{' * depth + "1" + '}"' * depth
            return f"package main\n\nfn main() -> void {{\n    let s = {expr}\n    let _ = s\n}}\n"

        # 128 nested template levels must succeed and remain exact.
        at_limit = _nested_template(128)
        first = _format_stdin(at_limit)
        self.assertEqual(first, at_limit)
        self.assertEqual(_format_stdin(first), at_limit)

        # 129 nested template levels must be rejected cleanly without crashing.
        over_limit = _nested_template(129)
        res_129 = _run_fmt_stdin(over_limit)
        self.assertEqual(res_129.returncode, 2)
        self.assertIn(
            "template nesting exceeds maximum depth",
            res_129.stderr.decode("utf-8", errors="replace"),
        )

        # 10,000+ nested template levels must not stack-overflow (no SIGSEGV / 139).
        deep = _nested_template(10005)
        res_deep = _run_fmt_stdin(deep)
        self.assertEqual(res_deep.returncode, 2)
        self.assertIn(
            "template nesting exceeds maximum depth",
            res_deep.stderr.decode("utf-8", errors="replace"),
        )

    def test_range_and_struct_spread_spacing(self):
        source = (
            "package main\n"
            "\n"
            "fn demo(p: P, s: []i64) -> Range {\n"
            "    let a = P { x: 1, ..p }\n"
            "    let b = P { ..p }\n"
            "    for i in ..10 {\n"
            "        let _ = i\n"
            "    }\n"
            "    let r = ..=10\n"
            "    let c = 0..10\n"
            "    let d = 0..=10\n"
            "    let e = s[..]\n"
            "    let f = (..10)\n"
            "    let _ = (a, b, r, c, d, e, f)\n"
            "    return ..10\n"
            "}\n"
        )
        unformatted = (
            "package main\n"
            "\n"
            "fn demo(p: P, s: []i64) -> Range {\n"
            "    let a = P { x: 1,..p }\n"
            "    let b = P {..p }\n"
            "    for i in..10 {\n"
            "        let _ = i\n"
            "    }\n"
            "    let r =..=10\n"
            "    let c = 0 .. 10\n"
            "    let d = 0 ..= 10\n"
            "    let e = s[ .. ]\n"
            "    let f = ( ..10 )\n"
            "    let _ = (a, b, r, c, d, e, f)\n"
            "    return..10\n"
            "}\n"
        )
        first = _format_stdin(unformatted)
        self.assertEqual(first, source)
        self.assertEqual(_format_stdin(first), source)


if __name__ == "__main__":
    unittest.main()
