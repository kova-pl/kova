"""Formatter preserves import boundaries across nested and multi-line block comments."""


def _format_and_verify_idempotent(kova, filename: str, content: str) -> str:
    source = kova.source(filename, content)
    kova.run("fmt", source)
    first = (kova.directory / source).read_text(encoding="utf-8")
    kova.run("fmt", "--check", source)
    kova.run("fmt", source)
    second = (kova.directory / source).read_text(encoding="utf-8")
    assert second == first
    kova.run("fmt", "--check", source)
    return first


def test_block_comment_open_brace_does_not_swallow_following_items(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "block_open_brace.kova",
        "import zz\n"
        "import z.{a} /* { */\n"
        "import b\n"
        "fn foo() -> i64 { return 0 }\n",
    )
    lines = formatted.splitlines()
    assert lines[:3] == [
        "import b",
        "import z.{ a } /* { */",
        "import zz",
    ] or (
        lines[0] == "import b"
        and "import z." in lines[1]
        and "/* { */" in lines[1]
        and lines[2] == "import zz"
    )
    assert lines.index("import zz") < next(i for i, line in enumerate(lines) if line.startswith("fn foo("))


def test_multiline_trailing_block_comment_with_brace(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "multiline_trailing.kova",
        "import z /*\n"
        "{\n"
        "*/\n"
        "import a\n"
        "fn foo() {}\n",
    )
    expected = (
        "import a\n"
        "import z /*\n"
        "{\n"
        "*/\n"
        "fn foo() {}\n"
    )
    assert formatted == expected


def test_nested_block_comment_with_braces(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "nested_block_comment.kova",
        "import z /* outer /* { */ } */\n"
        "import a\n"
        "fn foo() {}\n",
    )
    expected = (
        "import a\n"
        "import z /* outer /* { */ } */\n"
        "fn foo() {}\n"
    )
    assert formatted == expected


def test_multiline_braced_import_with_closing_brace_in_block_comment(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "braced_import_comment.kova",
        "import z.{\n"
        "    a, /* } */\n"
        "    b,\n"
        "}\n"
        "import c\n"
        "fn foo() {}\n",
    )
    assert formatted.startswith("import c\nimport z.{\n")
    assert "/* } */" in formatted
    assert formatted.index("import c\n") < formatted.index("import z.{")
    assert formatted.index("import z.{") < formatted.index("b,")
    assert formatted.index("b,") < formatted.index("fn foo()")


def test_block_comment_containing_standalone_fake_import_line(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "fake_import_in_comment.kova",
        "import z /*\n"
        "import fake\n"
        "*/\n"
        "/*\n"
        "import fake_between\n"
        "*/\n"
        "import a\n"
        "fn foo() {}\n",
    )
    assert formatted == (
        "/*\n"
        "import fake_between\n"
        "*/\n"
        "import a\n"
        "import z /*\n"
        "import fake\n"
        "*/\n"
        "fn foo() {}\n"
    )


def test_block_comment_outside_imports_containing_fake_imports_unchanged(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "fake_import_outside.kova",
        "fn bar() {}\n"
        "/*\n"
        "import fake_z\n"
        "import fake_a\n"
        "*/\n"
        "fn foo() {}\n",
    )
    assert "/*\nimport fake_z\nimport fake_a\n*/" in formatted


def test_line_comment_with_braces_on_imports(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "line_comment_braces.kova",
        "import z // {\n"
        "import a // }\n"
        "fn foo() {}\n",
    )
    assert formatted == (
        "import a // }\n"
        "import z // {\n"
        "fn foo() {}\n"
    )


def test_consecutive_multiline_block_comments_before_and_between_imports(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "consecutive_multiline_comments.kova",
        "/* first\n"
        "   block */\n"
        "/* second\n"
        "   block */\n"
        "import z\n"
        "/* third\n"
        "   block */\n"
        "/* fourth\n"
        "   block */\n"
        "import a\n"
        "fn foo() {}\n",
    )
    assert formatted == (
        "/* third\n"
        "   block */\n"
        "/* fourth\n"
        "   block */\n"
        "import a\n"
        "/* first\n"
        "   block */\n"
        "/* second\n"
        "   block */\n"
        "import z\n"
        "fn foo() {}\n"
    )


def test_plain_import_sorting_grouping_lazy_and_dedup(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "plain_imports.kova",
        "import zeta\n"
        "lazy import std.io\n"
        "import alpha\n"
        "import std.fs\n"
        "import alpha\n"
        "fn foo() {}\n",
    )
    assert formatted == (
        "import std.fs\n"
        "lazy import std.io\n"
        "\n"
        "import alpha\n"
        "import zeta\n"
        "fn foo() {}\n"
    )
