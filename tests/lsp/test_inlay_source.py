"""Tests for inlay source tokenization, block comments, and position mapping."""

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
INLAY_DIR = ROOT / "tools" / "lsp" / "inlay"
if str(INLAY_DIR) not in sys.path:
    sys.path.insert(0, str(INLAY_DIR))

from engine import Analysis, Options, function_parameters  # noqa: E402
from source import Source, Tokens  # noqa: E402


class InlaySourceBlockCommentsTest(unittest.TestCase):
    def test_single_line_block_comment_is_skipped(self):
        text = "let /* note */ x = /* empty /**/ */ 1 + /*/ still comment */ 2"
        tokens = Tokens(text)
        self.assertEqual([t.text for t in tokens.items], ["let", "x", "=", "1", "+", "2"])

        for token in tokens.items:
            byte_offset = len(text[:token.start].encode("utf-8"))
            self.assertEqual(tokens.by_byte[byte_offset], tokens.items.index(token))
            self.assertEqual(text[token.start:token.end], token.text)

    def test_multiline_block_comment_utf8_and_utf16_positions(self):
        text = (
            "fn main() -> i64 {\r\n"
            "    /* 中文😀\r\n"
            "       var fake = 1\r\n"
            "       ( [ { 'unclosed */\r\n"
            "    let copy = 42\r\n"
            "    return copy\r\n"
            "}\r\n"
        )
        source = Source(text)
        tokens = Tokens(text)

        words = [t.text for t in tokens.items]
        self.assertNotIn("fake", words)
        self.assertNotIn("unclosed", words)
        self.assertEqual(
            words,
            ["fn", "main", "(", ")", "->", "i64", "{", "let", "copy", "=", "42", "return", "copy", "}"],
        )

        # Brace pairing around the function body remains intact.
        open_brace = words.index("{")
        close_brace = words.index("}")
        self.assertEqual(tokens.pairs[open_brace], close_brace)
        self.assertEqual(tokens.openers[close_brace], open_brace)

        # Exact char offset, UTF-8 byte offset, and UTF-16 position for `copy`.
        copy_index = words.index("copy")
        copy_token = tokens.items[copy_index]
        expected_char = text.index("copy")
        expected_byte = len(text[:expected_char].encode("utf-8"))
        self.assertEqual(copy_token.start, expected_char)
        self.assertEqual(copy_token.end, expected_char + len("copy"))
        self.assertEqual(tokens.by_byte[expected_byte], copy_index)
        self.assertEqual(source.point(copy_token.start), (4, 8))
        self.assertEqual(source.point(copy_token.end), (4, 12))

    def test_nested_and_unterminated_block_comments(self):
        nested = (
            "/* outer /* inner var x = 1; ( ' */ still outer ) var y = 2 */\n"
            "fn after(a: i64, b: i64) -> i64 {\n"
            "    return a + b\n"
            "}\n"
        )
        tokens = Tokens(nested)
        self.assertEqual(
            [t.text for t in tokens.items],
            ["fn", "after", "(", "a", ":", "i64", ",", "b", ":", "i64", ")", "->", "i64", "{", "return", "a", "+", "b", "}"],
        )
        self.assertEqual(tokens.declaration_source(nested), nested)

        unterminated = "let a = 1\n/* unterminated /* nested */ var b = 2\nfn never() {}"
        unterminated_tokens = Tokens(unterminated)
        self.assertEqual([t.text for t in unterminated_tokens.items], ["let", "a", "=", "1"])
        self.assertEqual(unterminated_tokens.declaration_source(unterminated), unterminated)

    def test_var_inside_block_comment_is_not_rewritten(self):
        text = (
            "fn demo() -> i64 {\n"
            "    var before = 1\n"
            "    /* var commented = 2\n"
            "       var mut also_commented = 3\n"
            "       /* var nested_commented = 4 */\n"
            "    */\n"
            "    var after = before\n"
            "    return after\n"
            "}\n"
        )
        tokens = Tokens(text)
        rewritten = tokens.declaration_source(text)
        expected = (
            "fn demo() -> i64 {\n"
            "    let before = 1\n"
            "    /* var commented = 2\n"
            "       var mut also_commented = 3\n"
            "       /* var nested_commented = 4 */\n"
            "    */\n"
            "    let after = before\n"
            "    return after\n"
            "}\n"
        )
        self.assertEqual(rewritten, expected)

    def test_brackets_quotes_and_delimiters_in_comment_do_not_corrupt_following_code(self):
        text = (
            "/* unmatched ( [ { 'single quote \"double quote , ) */\n"
            "fn add(left: i64, /* , ) ' */ right: i64) -> i64 {\n"
            "    return call(left /* , ( ' */, right)\n"
            "}\n"
        )
        tokens = Tokens(text)
        words = [t.text for t in tokens.items]
        self.assertEqual(
            words,
            [
                "fn", "add", "(", "left", ":", "i64", ",", "right", ":", "i64", ")", "->", "i64", "{",
                "return", "call", "(", "left", ",", "right", ")",
                "}",
            ],
        )

        # Function parameters split cleanly even with comments inside the parameter list.
        self.assertEqual(function_parameters(text), [("left", "i64"), ("right", "i64")])

        # Call argument splitting ignores commas/parens/quotes inside block comments.
        call_open = words.index("call") + 1
        call_close = tokens.pairs[call_open]
        spans = tokens.parts(call_open + 1, call_close)
        arg_texts = [[tokens.text(i) for i in range(start, end)] for start, end in spans]
        self.assertEqual(arg_texts, [["left"], ["right"]])

    def test_inlay_hints_around_block_comments_match_uncommented_code(self):
        clean = (
            "fn add(left: i64, right: i64) -> i64 {\n"
            "    return left + right\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    var total = add(a_val, b_val)\n"
            "    return total\n"
            "}\n"
        )
        commented = (
            "/* var fake = 0; ( ' ) */\n"
            "fn add(left: i64, /* , ' ( */ right: i64) -> i64 {\n"
            "    return left + right\n"
            "}\n"
            "/* multiline 中文😀\n"
            "   var ignored = 99\n"
            "   /* nested ( ' */ */\n"
            "fn main() -> i64 {\n"
            "    var total = add(/* ' */ a_val /* , ) */, b_val)\n"
            "    return total\n"
            "}\n"
        )

        def collect_hints(text):
            tokens = Tokens(text)
            entry = "main.kova"
            add_def_offset = len(text[:text.index("add(")].encode("utf-8"))
            total_offset = len(text[:text.index("total =")].encode("utf-8"))
            call_offset = len(text[:text.rindex("add(")].encode("utf-8"))
            report = {
                "files": [{"path": entry}],
                "symbols": [
                    {
                        "file": entry,
                        "offset": add_def_offset,
                        "kind": "fn",
                        "name": "add",
                        "signature": "fn add(left: i64, right: i64) -> i64",
                    },
                    {
                        "file": entry,
                        "offset": total_offset,
                        "kind": "local",
                        "name": "total",
                        "type": "i64",
                    },
                ],
                "references": [
                    {
                        "file": entry,
                        "offset": call_offset,
                        "name": "add",
                        "target_kind": "fn",
                        "target_file": entry,
                        "target_offset": add_def_offset,
                        "target_name": "add",
                        "type": "fn(i64, i64) -> i64",
                    }
                ],
            }
            analysis = Analysis(tokens, report, [], Options())
            return analysis.run()

        clean_hints = collect_hints(clean)
        commented_hints = collect_hints(commented)
        self.assertEqual(
            [(h.kind, h.label, h.tooltip) for h in commented_hints],
            [(h.kind, h.label, h.tooltip) for h in clean_hints],
        )
        self.assertEqual(
            [(h.kind, h.label, h.tooltip) for h in commented_hints],
            [
                (1, ": i64", "Inferred type: i64"),
                (2, "left:", "Parameter left: i64 of add"),
                (2, "right:", "Parameter right: i64 of add"),
            ],
        )

        # Verify UTF-16 coordinates of the hints after the multiline UTF-8 block comment.
        commented_source = Source(commented)
        self.assertEqual(
            [commented_source.point(h.offset) for h in commented_hints],
            [
                (8, 13),  # right after `total`
                (8, 28),  # right before `a_val`
                (8, 45),  # right before `b_val`
            ],
        )

    def test_block_comment_inside_template_interpolation_and_line_comment_precedence(self):
        text = (
            '// /* line comment wins over block start\n'
            'let s = f"{ /* } */ value }"\n'
            'let literal = "/* not a comment"\n'
        )
        tokens = Tokens(text)
        self.assertEqual(
            [(t.kind, t.text) for t in tokens.items],
            [
                ("word", "let"),
                ("word", "s"),
                ("punct", "="),
                ("literal", 'f"{ /* } */ value }"'),
                ("word", "let"),
                ("word", "literal"),
                ("punct", "="),
                ("literal", '"/* not a comment"'),
            ],
        )

    def test_multiline_nested_block_comment_inside_template_interpolation(self):
        # Stage-1 conformance case: nested multiline block comment in a template hole.
        stage1 = '  f"{x /* } : \" /* nested */\r\n*/ ?? y:x}" z'
        stage1_tokens = Tokens(stage1)
        self.assertEqual(
            [(t.kind, t.text) for t in stage1_tokens.items],
            [
                ("literal", 'f"{x /* } : \" /* nested */\r\n*/ ?? y:x}"'),
                ("word", "z"),
            ],
        )

        # Multiline block comment inside a template call argument must not leak
        # `var` rewrites, corrupt delimiter pairs, break parameter inlay hints,
        # or skew UTF-16 coordinates on following lines.
        text = (
            'fn add(left: String, right: i64) -> i64 {\n'
            '    return right\n'
            '}\n'
            'fn main() -> i64 {\n'
            '    var total = add(f"{1 /* 中文😀\n'
            '        var leaked = 0; ( \'\n'
            '    */}", b_val)\n'
            '    return total\n'
            '}\n'
        )
        tokens = Tokens(text)
        rewritten = tokens.declaration_source(text)
        self.assertIn("let total = add(", rewritten)
        self.assertIn("var leaked = 0", rewritten)
        self.assertNotIn("let leaked = 0", rewritten)

        entry = "main.kova"
        add_def_offset = len(text[:text.index("add(")].encode("utf-8"))
        total_offset = len(text[:text.index("total =")].encode("utf-8"))
        call_offset = len(text[:text.rindex("add(")].encode("utf-8"))
        report = {
            "files": [{"path": entry}],
            "symbols": [
                {
                    "file": entry,
                    "offset": add_def_offset,
                    "kind": "fn",
                    "name": "add",
                    "signature": "fn add(left: String, right: i64) -> i64",
                },
                {
                    "file": entry,
                    "offset": total_offset,
                    "kind": "local",
                    "name": "total",
                    "type": "i64",
                },
            ],
            "references": [
                {
                    "file": entry,
                    "offset": call_offset,
                    "name": "add",
                    "target_kind": "fn",
                    "target_file": entry,
                    "target_offset": add_def_offset,
                    "target_name": "add",
                    "type": "fn(String, i64) -> i64",
                }
            ],
        }
        hints = Analysis(tokens, report, [], Options(skipLiterals=False)).run()
        self.assertEqual(
            [(h.kind, h.label, h.tooltip) for h in hints],
            [
                (1, ": i64", "Inferred type: i64"),
                (2, "left:", "Parameter left: String of add"),
                (2, "right:", "Parameter right: i64 of add"),
            ],
        )

        source = Source(text)
        self.assertEqual(
            [source.point(h.offset) for h in hints],
            [
                (4, 13),  # right after `total`
                (4, 20),  # right before `f"{1 ...`
                (6, 10),  # right before `b_val`
            ],
        )

    def test_unterminated_block_comment_inside_template_interpolation_consumes_to_eof(self):
        text = (
            'let s = f"{1 /* unterminated\n'
            'var leaked = 0\n'
            'fn never(a: i64) { ( }\n'
        )
        tokens = Tokens(text)
        self.assertEqual(
            [(t.kind, t.text) for t in tokens.items],
            [
                ("word", "let"),
                ("word", "s"),
                ("punct", "="),
                ("literal", 'f"{1 /* unterminated\nvar leaked = 0\nfn never(a: i64) { ( }\n'),
            ],
        )
        self.assertEqual(tokens.declaration_source(text), text)
        self.assertEqual(tokens.pairs, {})


if __name__ == "__main__":
    unittest.main()
