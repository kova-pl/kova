"""Formatter preserves complete multiline block comments when deduplicating imports."""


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


def test_duplicate_import_preserves_distinct_multiline_block_comments(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "distinct_multiline_blocks.kova",
        "/*\n"
        " * shared header\n"
        " * first reason\n"
        " */\n"
        "import std.io\n"
        "/*\n"
        " * shared header\n"
        " * second reason\n"
        " */\n"
        "import std.io\n"
        "fn main() {}\n",
    )
    expected = (
        "/*\n"
        " * shared header\n"
        " * first reason\n"
        " */\n"
        "/*\n"
        " * shared header\n"
        " * second reason\n"
        " */\n"
        "import std.io\n"
        "fn main() {}\n"
    )
    assert formatted == expected
    kova.run("check", "distinct_multiline_blocks.kova")


def test_duplicate_import_skips_identical_multiline_block_comment_as_whole(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "identical_multiline_blocks.kova",
        "/*\n"
        " * identical block\n"
        " * second line\n"
        " */\n"
        "import std.io\n"
        "/*\n"
        " * identical block\n"
        " * second line\n"
        " */\n"
        "import std.io\n"
        "fn main() {}\n",
    )
    expected = (
        "/*\n"
        " * identical block\n"
        " * second line\n"
        " */\n"
        "import std.io\n"
        "fn main() {}\n"
    )
    assert formatted == expected
    kova.run("check", "identical_multiline_blocks.kova")


def test_duplicate_import_preserves_blank_lines_and_nested_block_comments(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "nested_and_blank_lines.kova",
        "/*\n"
        "outer A\n"
        "\n"
        "/* nested */\n"
        "*/\n"
        "import std.io\n"
        "/*\n"
        "outer B\n"
        "\n"
        "/* nested */\n"
        "*/\n"
        "import std.io\n"
        "fn main() {}\n",
    )
    expected = (
        "/*\n"
        "outer A\n"
        "\n"
        "/* nested */\n"
        "*/\n"
        "/*\n"
        "outer B\n"
        "\n"
        "/* nested */\n"
        "*/\n"
        "import std.io\n"
        "fn main() {}\n"
    )
    assert formatted == expected
    kova.run("check", "nested_and_blank_lines.kova")


def test_duplicate_import_mixed_line_and_multiline_block_comments(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "mixed_comments_dedup.kova",
        "// shared note\n"
        "/*\n"
        "block A\n"
        "*/\n"
        "import alpha\n"
        "// shared note\n"
        "/*\n"
        "block A\n"
        "*/\n"
        "/*\n"
        "block B\n"
        "*/\n"
        "import alpha\n"
        "// unique note\n"
        "/*\n"
        "block B\n"
        "*/\n"
        "import alpha\n"
        "fn foo() {}\n",
    )
    expected = (
        "// shared note\n"
        "/*\n"
        "block A\n"
        "*/\n"
        "/*\n"
        "block B\n"
        "*/\n"
        "// unique note\n"
        "import alpha\n"
        "fn foo() {}\n"
    )
    assert formatted == expected


def test_duplicate_import_empty_leading_merged_with_multiline_block(kova):
    formatted = _format_and_verify_idempotent(
        kova,
        "empty_then_multiline.kova",
        "import alpha\n"
        "/*\n"
        "attached to duplicate\n"
        "*/\n"
        "import alpha\n"
        "fn foo() {}\n",
    )
    expected = (
        "/*\n"
        "attached to duplicate\n"
        "*/\n"
        "import alpha\n"
        "fn foo() {}\n"
    )
    assert formatted == expected
