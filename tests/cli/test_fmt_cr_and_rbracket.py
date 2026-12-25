"""Formatter preserves CR/CRLF line boundaries and bracket operator spacing."""

import subprocess


def _format_bytes_and_verify_idempotent(kova, filename: str, raw: bytes) -> str:
    path = kova.directory / filename
    path.write_bytes(raw)
    kova.run("fmt", filename)
    first_bytes = path.read_bytes()
    assert b"\r" not in first_bytes
    first = first_bytes.decode("utf-8")
    kova.run("fmt", "--check", filename)
    kova.run("fmt", filename)
    assert path.read_bytes() == first_bytes
    kova.run("fmt", "--check", filename)
    return first


def _format_stdin(kova, raw: bytes) -> str:
    result = subprocess.run(
        [str(kova.executable), "fmt", "--stdin"],
        input=raw,
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert b"\r" not in result.stdout
    return result.stdout.decode("utf-8")


def test_cr_after_line_comment_breaks_line(kova):
    formatted = _format_bytes_and_verify_idempotent(
        kova,
        "cr_comment.kova",
        b"// header\rfn main() {}\r",
    )
    assert formatted == "// header\nfn main() {}\n"
    kova.run("check", "cr_comment.kova")
    assert _format_stdin(kova, b"// header\rfn main() {}") == "// header\nfn main() {}\n"


def test_cr_and_crlf_logical_newline_counting(kova):
    cr_blank = _format_bytes_and_verify_idempotent(
        kova,
        "cr_blank.kova",
        b"// header\r\r// second\rfn main() {\r    // body\r    let x = 1\r}\r",
    )
    assert cr_blank == (
        "// header\n"
        "\n"
        "// second\n"
        "fn main() {\n"
        "    // body\n"
        "    let x = 1\n"
        "}\n"
    )
    kova.run("check", "cr_blank.kova")

    crlf_single = _format_bytes_and_verify_idempotent(
        kova,
        "crlf_single.kova",
        b"// header\r\nfn main() {\r\n    let x = 1\r\n}\r\n",
    )
    assert crlf_single == "// header\nfn main() {\n    let x = 1\n}\n"
    kova.run("check", "crlf_single.kova")

    crlf_blank = _format_bytes_and_verify_idempotent(
        kova,
        "crlf_blank.kova",
        b"// header\r\n\r\nfn main() {}\r\n",
    )
    assert crlf_blank == "// header\n\nfn main() {}\n"
    kova.run("check", "crlf_blank.kova")


def test_rbracket_binary_operators_keep_spaces(kova):
    raw = (
        b"fn compute(x: []i64, y: i64, mask: i64) -> i64 {\n"
        b"    let a = x[0] - 1\n"
        b"    let b = x[0] + y\n"
        b"    let c = x[0] * 2\n"
        b"    let d = x[0] & mask\n"
        b"    return a + b + c + d\n"
        b"}\n"
    )
    formatted = _format_bytes_and_verify_idempotent(kova, "rbracket_ops.kova", raw)
    assert formatted == raw.decode("utf-8")
    kova.run("check", "rbracket_ops.kova")

    tight_input = (
        b"fn compute(x: []i64, y: i64, mask: i64) -> i64 {\n"
        b"    let a = x[0]-1\n"
        b"    let b = x[0]+y\n"
        b"    let c = x[0]*2\n"
        b"    let d = x[0]&mask\n"
        b"    return a + b + c + d\n"
        b"}\n"
    )
    normalized = _format_bytes_and_verify_idempotent(kova, "rbracket_ops_tight.kova", tight_input)
    assert normalized == raw.decode("utf-8")
    kova.run("check", "rbracket_ops_tight.kova")


def test_rbracket_chained_indexing_and_calls_keep_operator_spaces(kova):
    raw = (
        b"fn first(xs: []i64) -> []i64 { return xs }\n"
        b"fn calc(matrix: [][]i64, mask: i64) -> i64 {\n"
        b"    let a = matrix[0][1] - 1\n"
        b"    let b = first(matrix[0])[0] + 2\n"
        b"    let c = [10, 20][0] * 3\n"
        b"    let d = matrix[0][0] & mask\n"
        b"    return a + b + c + d\n"
        b"}\n"
    )
    formatted = _format_bytes_and_verify_idempotent(kova, "rbracket_chained.kova", raw)
    assert formatted == raw.decode("utf-8")
    kova.run("check", "rbracket_chained.kova")


def test_newline_prefix_operators_after_rbracket_and_multiline_plus(kova):
    raw = (
        b"fn demo(xs: []i64, ptr: *mut i64, n: i64, a: i64, b: i64) -> i64 {\n"
        b"    let v = xs[0]\n"
        b"    unsafe {\n"
        b"        *ptr = v\n"
        b"    }\n"
        b"    let m = match n {\n"
        b"        0 => xs[0]\n"
        b"        -1 => 1\n"
        b"        _ => 2\n"
        b"    }\n"
        b"    let sum = a\n"
        b"        + b\n"
        b"    let sum2 = xs[0]\n"
        b"        + b\n"
        b"    return m + sum + sum2\n"
        b"}\n"
    )
    formatted = _format_bytes_and_verify_idempotent(kova, "newline_prefix.kova", raw)
    assert formatted == (
        "fn demo(xs: []i64, ptr: *mut i64, n: i64, a: i64, b: i64) -> i64 {\n"
        "    let v = xs[0]\n"
        "    unsafe {\n"
        "        *ptr = v\n"
        "    }\n"
        "    let m = match n {\n"
        "        0 => xs[0]\n"
        "        -1 => 1\n"
        "        _ => 2\n"
        "    }\n"
        "    let sum = a\n"
        "    + b\n"
        "    let sum2 = xs[0]\n"
        "    + b\n"
        "    return m + sum + sum2\n"
        "}\n"
    )
    kova.run("check", "newline_prefix.kova")

    addr_snippet = (
        b"fn addr_after_rbracket(xs: []i64, x: i64) {\n"
        b"    let _v = xs[0]\n"
        b"    let _p = &x\n"
        b"}\n"
    )
    assert _format_stdin(kova, addr_snippet) == addr_snippet.decode("utf-8")

    bare_line_start = (
        b"fn bare(xs: []i64, ptr: *mut i64, x: i64) {\n"
        b"    let v = xs[0]\n"
        b"    *ptr = v\n"
        b"    -1\n"
        b"    &x\n"
        b"}\n"
    )
    assert _format_stdin(kova, bare_line_start) == bare_line_start.decode("utf-8")


def test_nested_slice_array_types_postfix_indexing_and_array_literals(kova):
    nested_types = (
        b"type Grid = [4][4]*u8\n"
        b"fn nested[T](m: [][]i64, pp: [][]*T, g: [4][4]*u8, mp: [][]*mut u8) -> [][]i64 {\n"
        b"    let _pp = pp\n"
        b"    let _g = g\n"
        b"    let _mp = mp\n"
        b"    return m\n"
        b"}\n"
    )
    formatted = _format_bytes_and_verify_idempotent(kova, "nested_types.kova", nested_types)
    assert formatted == nested_types.decode("utf-8")
    kova.run("check", "nested_types.kova")

    spaced_types = (
        b"type Grid = [4] [4] * u8\n"
        b"fn nested[T](m: [] [] i64, pp: [] [] * T, g: [4] [4] * u8, mp: [] [] * mut u8) -> [] [] i64 {\n"
        b"    let _pp = pp\n"
        b"    let _g = g\n"
        b"    let _mp = mp\n"
        b"    return m\n"
        b"}\n"
    )
    assert _format_stdin(kova, spaced_types) == nested_types.decode("utf-8")

    postfix_raw = (
        b"fn try_index(xs: Option[[]i64]) -> Option[i64] {\n"
        b"    return Some(xs?[0] - 1)\n"
        b"}\n"
        b"fn postfix(t: ([]i64, i64), xs: []i64) -> i64 {\n"
        b"    let a = t.0[0] - 1\n"
        b"    let b = { xs }[0] - 1\n"
        b"    let c = [1][0] - 1\n"
        b"    let d = [1][0] * 2\n"
        b"    let e = [1][0] & 1\n"
        b"    return a + b + c + d + e\n"
        b"}\n"
    )
    postfix_fmt = _format_bytes_and_verify_idempotent(kova, "postfix_indexing.kova", postfix_raw)
    assert postfix_fmt == postfix_raw.decode("utf-8")
    kova.run("check", "postfix_indexing.kova")

    postfix_ugly = (
        b"fn try_index(xs: Option[[]i64]) -> Option[i64] {\n"
        b"    return Some(xs? [0]-1)\n"
        b"}\n"
        b"fn postfix(t: ([]i64, i64), xs: []i64) -> i64 {\n"
        b"    let a = t.0 [0]-1\n"
        b"    let b = { xs } [0]-1\n"
        b"    let c = [1][0]-1\n"
        b"    let d = [1][0]*2\n"
        b"    let e = [1][0]&1\n"
        b"    return a + b + c + d + e\n"
        b"}\n"
    )
    assert _format_stdin(kova, postfix_ugly) == postfix_raw.decode("utf-8")

    expr_snippets = (
        b"fn exprs() {\n"
        b"    let a = \"a\"[0] & 1\n"
        b"    let b = [1, 2] + [3, 4]\n"
        b"    let c = [1] - 1\n"
        b"}\n"
    )
    expr_snippets_ugly = (
        b"fn exprs() {\n"
        b"    let a = \"a\" [0]&1\n"
        b"    let b = [1, 2]+[3, 4]\n"
        b"    let c = [1]-1\n"
        b"}\n"
    )
    assert _format_stdin(kova, expr_snippets) == expr_snippets.decode("utf-8")
    assert _format_stdin(kova, expr_snippets_ugly) == expr_snippets.decode("utf-8")


def test_cr_crlf_multiline_block_comments_and_cr_bang(kova):
    cr_block = _format_bytes_and_verify_idempotent(
        kova,
        "cr_block_comment.kova",
        b"/* a\rb */fn main() {}\r",
    )
    assert cr_block == "/* a\nb */\nfn main() {}\n"
    kova.run("check", "cr_block_comment.kova")

    crlf_block = _format_bytes_and_verify_idempotent(
        kova,
        "crlf_block_comment.kova",
        b"/* a\r\nb */fn main() {}\r\n",
    )
    assert crlf_block == "/* a\nb */\nfn main() {}\n"
    kova.run("check", "crlf_block_comment.kova")

    nested_block = _format_bytes_and_verify_idempotent(
        kova,
        "nested_cr_block_comment.kova",
        b"/* outer\r/* inner */\r\nend */fn main() {}\r\n",
    )
    assert nested_block == "/* outer\n/* inner */\nend */\nfn main() {}\n"
    kova.run("check", "nested_cr_block_comment.kova")

    cr_bang_valid = _format_bytes_and_verify_idempotent(
        kova,
        "cr_bang_valid.kova",
        b"fn neg(a: bool) -> bool {\r    let x = a\r    !x\r}\r",
    )
    assert cr_bang_valid == (
        "fn neg(a: bool) -> bool {\n"
        "    let x = a\n"
        "    !x\n"
        "}\n"
    )
    kova.run("check", "cr_bang_valid.kova")
    assert _format_stdin(kova, b"a\r!b\r") == "a\n!b\n"

    legacy_err = subprocess.run(
        [str(kova.executable), "fmt", "--stdin"],
        input=b"fn f() -> i64 ! String {}\n",
        capture_output=True,
        timeout=60,
    )
    assert legacy_err.returncode != 0
    assert b"Result[T, E]" in legacy_err.stderr or b"Result[T, E]" in legacy_err.stdout


def test_tight_bracket_types_and_generics_stay_tight(kova):
    raw = (
        b"struct Box[T] {\n"
        b"    items: []T,\n"
        b"}\n"
        b"fn helper[T](e: []T, ptrs: []*T, refs: []&T, fixed: [4]*u8) -> Box[[]T] {\n"
        b"    let _p = ptrs\n"
        b"    let _r = refs\n"
        b"    let _f = fixed\n"
        b"    return Box { items: e }\n"
        b"}\n"
    )
    formatted = _format_bytes_and_verify_idempotent(kova, "tight_brackets.kova", raw)
    assert formatted == raw.decode("utf-8")

    snippet = (
        b"fn demo[T](x: []i64, y: i64, mask: i64, e: []T) {\n"
        b"    let a = x[0] - 1\n"
        b"    let b = x[0] + y\n"
        b"    let c = x[0] * 2\n"
        b"    let d = x[0] & mask\n"
        b"    let _e: []T = e\n"
        b"}\n"
    )
    assert _format_stdin(kova, snippet) == snippet.decode("utf-8")
