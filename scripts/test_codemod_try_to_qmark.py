#!/usr/bin/env python3

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("codemod_try_to_qmark.py")
SPEC = importlib.util.spec_from_file_location("codemod_try_to_qmark", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
transform = MODULE.transform


class TransformCases(unittest.TestCase):
    def check(self, before: str, after: str) -> None:
        self.assertEqual(after, transform(before))

    def test_simple_call(self) -> None:
        self.check("let x = try foo()", "let x = foo()?")

    def test_identifier_containing_try(self) -> None:
        self.check("let x = try_get() + retry()", "let x = try_get() + retry()")

    def test_method_named_try(self) -> None:
        self.check("let x = value.try()", "let x = value.try()")

    def test_field_label_named_try(self) -> None:
        self.check("let x = Foo { try: 1 }", "let x = Foo { try: 1 }")

    def test_normal_string(self) -> None:
        self.check('let s = "try foo()"', 'let s = "try foo()"')

    def test_escaped_string(self) -> None:
        self.check('let s = "\\\\\\" try foo()"', 'let s = "\\\\\\" try foo()"')

    def test_raw_string(self) -> None:
        self.check('let s = r"try foo()"', 'let s = r"try foo()"')

    def test_raw_hashed_string(self) -> None:
        self.check('let s = r#"try foo()"#' , 'let s = r#"try foo()"#')

    def test_triple_string(self) -> None:
        self.check('let s = """try foo()"""', 'let s = """try foo()"""')

    def test_char_literal(self) -> None:
        self.check("let c = 't' // try foo()", "let c = 't' // try foo()")

    def test_char_with_apostrophe_escape(self) -> None:
        self.check("let c = '\\''; let x = try foo()", "let c = '\\''; let x = foo()?")

    def test_line_comment(self) -> None:
        self.check("// try foo()\nlet x = 1", "// try foo()\nlet x = 1")

    def test_nested_block_comment(self) -> None:
        self.check("/* try foo() /* try bar() */ */ let x = 1", "/* try foo() /* try bar() */ */ let x = 1")

    def test_chained_try(self) -> None:
        # Must parenthesize so `?` + `?` does not lex as `??` (TOK_QUESTION_QUESTION).
        self.check("let x = try try foo()", "let x = (foo()?)?")

    def test_unary_not_operand(self) -> None:
        self.check("let x = try !foo()", "let x = (!foo())?")

    def test_unary_minus_operand(self) -> None:
        self.check("let x = try -foo()", "let x = (-foo())?")

    def test_unary_move_operand(self) -> None:
        self.check("let x = try move value", "let x = (move value)?")

    def test_postfix_chain(self) -> None:
        self.check(
            "let x = try a.b[i](x, y).c()",
            "let x = a.b[i](x, y).c()?",
        )

    def test_generic_call(self) -> None:
        self.check("let x = try foo[T](x)", "let x = foo[T](x)?")

    def test_struct_literal(self) -> None:
        self.check("let x = try Foo { a: 1 }", "let x = Foo { a: 1 }?")

    def test_empty_struct_literal(self) -> None:
        self.check("let x = try Foo {}", "let x = Foo {}?")

    def test_parenthesized_expression(self) -> None:
        self.check("let x = try (foo())", "let x = (foo())?")

    def test_block_expression(self) -> None:
        self.check("let x = try { foo() }", "let x = ({ foo() })?")

    def test_if_expression(self) -> None:
        self.check("let x = try if c { a } else { b }", "let x = (if c { a } else { b })?")

    def test_if_else_if_expression(self) -> None:
        self.check(
            "let x = try if a { 1 } else if b { 2 } else { 3 }",
            "let x = (if a { 1 } else if b { 2 } else { 3 })?",
        )

    def test_match_expression(self) -> None:
        self.check("let x = try match value { 0 => a, _ => b }", "let x = (match value { 0 => a, _ => b })?")

    def test_unsafe_expression(self) -> None:
        self.check("let x = try unsafe { read() }", "let x = (unsafe { read() })?")

    def test_nested_try_in_arguments(self) -> None:
        self.check("let x = try f(try g())", "let x = f(g()?)?")

    def test_nested_try_through_multiple_arguments(self) -> None:
        self.check(
            "let x = try f(a, try g(b, try h()))",
            "let x = f(a, g(b, h()?)?)?",
        )

    def test_multiline_call(self) -> None:
        self.check(
            "let x = try f(\n    try g(\n        1,\n    ),\n)",
            "let x = f(\n    g(\n        1,\n    )?,\n)?",
        )

    def test_multiple_statements(self) -> None:
        self.check(
            "let a = try f()\nlet b = try g()",
            "let a = f()?\nlet b = g()?",
        )

    def test_optional_field_and_try(self) -> None:
        self.check("let x = try a?.b()", "let x = a?.b()?")

    def test_index_expression(self) -> None:
        self.check("let x = try values[i + 1]", "let x = values[i + 1]?")

    def test_expression_stops_before_as_cast(self) -> None:
        self.check("let x = (try foo()) as T", "let x = (foo()?) as T")

    def test_binary_operator_stops_operand(self) -> None:
        self.check("let x = try foo() + 1", "let x = foo()? + 1")

    def test_range_operator_stops_operand(self) -> None:
        # Must parenthesize so `?` + `..` does not lex as `?.` (TOK_QUESTION_DOT) + `.`.
        self.check("let x = try foo()..bar()", "let x = (foo()?)..bar()")

    def test_if_let_block_not_eaten_as_struct_literal(self) -> None:
        self.check(
            "if let Some(anchor) = try checked {\n    break\n}",
            "if let Some(anchor) = checked? {\n    break\n}",
        )

    def test_if_and_match_block_not_eaten_as_struct_literal(self) -> None:
        self.check("if try flag { run() }", "if flag? { run() }")
        self.check("match try val { Ok(v) => v, _ => 0 }", "match val? { Ok(v) => v, _ => 0 }")

    def test_null_coalesce_stops_operand(self) -> None:
        self.check("let x = try a ?? b", "let x = a? ?? b")
        self.check("let x = try a??b", "let x = (a?)??b")

    def test_unary_prefix_before_try(self) -> None:
        self.check("let x = !try foo()", "let x = !foo()?")
        self.check("let x = -try foo()", "let x = -foo()?")

    def test_placement_new_operand(self) -> None:
        self.check("let x = try new(arena) Foo { a: 1 }", "let x = (new(arena) Foo { a: 1 })?")

    def test_inferred_enum_variant_operand(self) -> None:
        self.check("let x = try .Ok(1)", "let x = .Ok(1)?")

    def test_fn_named_try_untouched(self) -> None:
        self.check("fn try(x: i64) -> i64 { return x }", "fn try(x: i64) -> i64 { return x }")

    def test_newline_paren_not_eaten_as_call(self) -> None:
        self.check("let x = try foo\n(bar)", "let x = foo?\n(bar)")

    def test_struct_field_value_try(self) -> None:
        self.check("let x = S { field: try foo(), other: try bar() }", "let x = S { field: foo()?, other: bar()? }")

    def test_coalesce_rhs_try(self) -> None:
        self.check("let x = first ?? try fallback", "let x = first ?? fallback?")

    def test_static_colon_colon_try_untouched(self) -> None:
        self.check("let x = Foo::try(1)", "let x = Foo::try(1)")

    def test_comment_between_try_and_operand_is_preserved(self) -> None:
        self.check("let x = try /* keep */ foo()", "let x = /* keep */ foo()?")

    def test_idempotent(self) -> None:
        source = (
            "let x = try f(try g())\n"
            "let y = try Foo { a: 1 }\n"
            "let z = try try h()\n"
            "if let Some(v) = try checked { break }\n"
            "let w = try opt ?? fallback\n"
        )
        once = transform(source)
        self.assertEqual(once, transform(once))

    def test_question_mark_chain_remains_stable(self) -> None:
        self.check("let x = foo()? + bar()?", "let x = foo()? + bar()?")

    def test_cli_exclude_glob(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "keep.keel").write_text("let x = try foo()\n", encoding="utf-8")
            (root / "skip.keel").write_text("let x = try foo()\n", encoding="utf-8")
            self.assertEqual(0, MODULE.main(["--write", "--exclude-glob", "skip.keel", str(root)]))
            self.assertEqual("let x = foo()?\n", (root / "keep.keel").read_text(encoding="utf-8"))
            self.assertEqual("let x = try foo()\n", (root / "skip.keel").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
