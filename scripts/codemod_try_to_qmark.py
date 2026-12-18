#!/usr/bin/env python3
"""Rewrite Kova prefix ``try expr`` to the postfix ``expr?`` form.

The scanner deliberately does not use a regular expression over the whole
file: strings, raw strings, character literals, line comments, and nested
block comments must not be rewritten.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional


SOURCE_SUFFIXES = {".keel", ".kova", ".kov"}
UNARY_KEYWORDS = {"move", "new", "try"}
UNARY_PUNCT = {"!", "-", "~", "*", "&"}
CONTROL_KEYWORDS = {"if", "match", "unsafe", "loop", "while", "for"}


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class Comment:
    start: int
    end: int


def _scan_quoted(text: str, start: int, quote: str, *, escapes: bool) -> int:
    i = start + 1
    while i < len(text):
        ch = text[i]
        if escapes and ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    return len(text)


def _scan_triple(text: str, start: int, quote: str = '"') -> int:
    marker = quote * 3
    end = text.find(marker, start + 3)
    return len(text) if end < 0 else end + 3


def _raw_string_end(text: str, start: int) -> Optional[int]:
    if start >= len(text) or text[start] != "r":
        return None
    i = start + 1
    hashes = 0
    while i < len(text) and text[i] == "#":
        hashes += 1
        i += 1
    if i >= len(text) or text[i] != '"':
        return None
    triple = text.startswith('"""', i)
    marker = ('"""' if triple else '"') + ("#" * hashes)
    body_start = i + (3 if triple else 1)
    end = text.find(marker, body_start)
    return len(text) if end < 0 else end + len(marker)


def scan(text: str) -> tuple[list[Token], list[Comment]]:
    tokens: list[Token] = []
    comments: list[Comment] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i + 2)
            if end < 0:
                end = n
            comments.append(Comment(i, end))
            i = end
            continue
        if text.startswith("/*", i):
            depth = 1
            j = i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth += 1
                    j += 2
                elif text.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            end = j
            comments.append(Comment(i, end))
            i = end
            continue
        raw_end = _raw_string_end(text, i)
        if raw_end is not None:
            tokens.append(Token("string", text[i:raw_end], i, raw_end))
            i = raw_end
            continue
        if text.startswith('"""', i):
            end = _scan_triple(text, i)
            tokens.append(Token("string", text[i:end], i, end))
            i = end
            continue
        if ch == '"':
            end = _scan_quoted(text, i, '"', escapes=True)
            tokens.append(Token("string", text[i:end], i, end))
            i = end
            continue
        if ch == "'":
            end = _scan_quoted(text, i, "'", escapes=True)
            newline = text.find("\n", i, end)
            if end > i + 1 and newline < 0:
                tokens.append(Token("char", text[i:end], i, end))
                i = end
                continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            tokens.append(Token("ident", text[i:j], i, j))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            if j < n and text[j] == "." and j + 1 < n and text[j + 1].isdigit():
                j += 1
                while j < n and (text[j].isdigit() or text[j] == "_"):
                    j += 1
            tokens.append(Token("number", text[i:j], i, j))
            i = j
            continue
        tokens.append(Token("punct", ch, i, i + 1))
        i += 1
    return tokens, comments


def _close_token(tokens: list[Token], start: int) -> Optional[int]:
    if start >= len(tokens) or tokens[start].text not in {"(", "[", "{"}:
        return None
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[tokens[start].text]]
    for i in range(start + 1, len(tokens)):
        text = tokens[i].text
        if tokens[i].kind != "punct":
            continue
        if text in pairs:
            stack.append(pairs[text])
        elif text in {")", "]", "}"}:
            if not stack or text != stack[-1]:
                return None
            stack.pop()
            if not stack:
                return i
    return None


def _is_ident(tokens: list[Token], i: int, value: str) -> bool:
    return 0 <= i < len(tokens) and tokens[i].kind == "ident" and tokens[i].text == value


def _first_block(tokens: list[Token], start: int) -> Optional[int]:
    depth = 0
    for i in range(start, len(tokens)):
        text = tokens[i].text
        if tokens[i].kind != "punct":
            continue
        if text in {"(", "["}:
            depth += 1
        elif text in {")", "]"}:
            depth = max(0, depth - 1)
        elif text == "{" and depth == 0:
            return i
    return None


def _parse_if(src: str, tokens: list[Token], start: int) -> Optional[int]:
    body = _first_block(tokens, start + 1)
    if body is None:
        return None
    close = _close_token(tokens, body)
    if close is None:
        return None
    end = close + 1
    if _is_ident(tokens, end, "else"):
        if _is_ident(tokens, end + 1, "if"):
            nested = _parse_if(src, tokens, end + 1)
            return nested
        if end + 1 < len(tokens) and tokens[end + 1].text == "{":
            close_else = _close_token(tokens, end + 1)
            return None if close_else is None else close_else + 1
        parsed = _parse_unary(src, tokens, end + 1)
        return None if parsed is None else parsed[0]
    return end


def _parse_keyword_block(tokens: list[Token], start: int) -> Optional[int]:
    body = _first_block(tokens, start + 1)
    if body is None:
        return None
    close = _close_token(tokens, body)
    return None if close is None else close + 1


def _parse_primary(src: str, tokens: list[Token], start: int) -> Optional[tuple[int, bool, Optional[str]]]:
    if start >= len(tokens):
        return None
    token = tokens[start]
    if token.kind == "ident":
        if token.text == "if":
            end = _parse_if(src, tokens, start)
        elif token.text in CONTROL_KEYWORDS:
            end = _parse_keyword_block(tokens, start)
        else:
            end = start + 1
        is_path = token.text not in CONTROL_KEYWORDS
        return None if end is None else (end, is_path, token.text if is_path else None)
    if token.kind in {"string", "char", "number"}:
        return start + 1, False, None
    if token.text in {"(", "[", "{"}:
        close = _close_token(tokens, start)
        return None if close is None else (close + 1, False, None)
    if token.text == "." and start + 1 < len(tokens) and tokens[start + 1].kind == "ident":
        return start + 2, False, None
    if token.text == "#":
        inner = _parse_primary(src, tokens, start + 1)
        return None if inner is None else (inner[0], False, None)
    if token.text == "|":
        # A closure is an operand-shaped primary. Its body ends at the first
        # complete expression after the closing parameter bar.
        close_bar = start + 1
        while close_bar < len(tokens) and tokens[close_bar].text != "|":
            if tokens[close_bar].text in {"(", "[", "{"}:
                close = _close_token(tokens, close_bar)
                if close is None:
                    return None
                close_bar = close + 1
            else:
                close_bar += 1
        if close_bar >= len(tokens):
            return None
        body = _parse_unary(src, tokens, close_bar + 1)
        return None if body is None else (body[0], False, None)
    return None


def _is_struct_literal_brace(tokens: list[Token], brace_idx: int, last_ident: Optional[str]) -> bool:
    if brace_idx + 1 >= len(tokens):
        return False
    first = tokens[brace_idx + 1]
    is_type_name = bool(last_ident) and last_ident[0].isupper()
    # Empty struct literal: `Foo {}`
    if first.text == "}":
        return is_type_name
    if brace_idx + 2 >= len(tokens):
        return False
    second = tokens[brace_idx + 2]
    # Struct spread: `Foo { ..base }`
    if first.text == "." and second.text == "." and first.end == second.start:
        return True
    # Named field initializer: `Foo { a: 1 }`
    if first.kind == "ident" and second.text == ":":
        return True
    # Shorthand field initializer: `Foo { a, b }`
    if first.kind == "ident" and second.text == ",":
        return is_type_name
    return False


def _parse_postfix(
    src: str,
    tokens: list[Token],
    start: int,
    path_like: bool,
    last_ident: Optional[str],
) -> tuple[int, bool]:
    i = start
    while i < len(tokens):
        text = tokens[i].text
        if text in {"(", "["}:
            # Match Kova's same-line rule: a `(` or `[` on a new line starts a new statement/expr.
            if i > 0 and "\n" in src[tokens[i - 1].end : tokens[i].start]:
                break
            close = _close_token(tokens, i)
            if close is None:
                break
            i = close + 1
            path_like = path_like and text == "["
            continue
        if text == ".":
            if (
                i + 1 >= len(tokens)
                or tokens[i + 1].text in {".", "="}
                or tokens[i + 1].text in {")", "]", "}"}
            ):
                break
            if tokens[i + 1].kind == "ident":
                last_ident = tokens[i + 1].text
            else:
                path_like = False
                last_ident = None
            i += 2
            continue
        if text == "?":
            # Stop before binary `??` (null-coalescing operator).
            if i + 1 < len(tokens) and tokens[i + 1].text == "?" and tokens[i].end == tokens[i + 1].start:
                break
            path_like = False
            last_ident = None
            i += 1
            continue
        if text == "{" and path_like and _is_struct_literal_brace(tokens, i, last_ident):
            close = _close_token(tokens, i)
            if close is None:
                break
            i = close + 1
            path_like = False
            last_ident = None
            continue
        break
    return i, path_like


def _parse_unary(src: str, tokens: list[Token], start: int) -> Optional[tuple[int, bool]]:
    """Return (exclusive end token, needs-parentheses)."""
    if start >= len(tokens):
        return None
    token = tokens[start]
    if token.kind == "ident" and token.text == "new":
        nxt = start + 1
        if nxt < len(tokens) and tokens[nxt].text == "(":
            close = _close_token(tokens, nxt)
            if close is not None and close + 1 < len(tokens):
                inner = _parse_unary(src, tokens, close + 1)
                if inner is not None:
                    return inner[0], True
        inner = _parse_unary(src, tokens, start + 1)
        return None if inner is None else (inner[0], True)
    if token.text in UNARY_PUNCT or (token.kind == "ident" and token.text in UNARY_KEYWORDS):
        inner = _parse_unary(src, tokens, start + 1)
        return None if inner is None else (inner[0], True)
    primary = _parse_primary(src, tokens, start)
    if primary is None:
        return None
    end, path_like, last_ident = primary
    end, _ = _parse_postfix(src, tokens, end, path_like, last_ident)
    first = tokens[start].text
    needs_parens = first in {"{", "["} or (tokens[start].kind == "ident" and first in CONTROL_KEYWORDS)
    return end, needs_parens


DECL_BEFORE_TRY = {"fn", "struct", "enum", "trait", "type", "package", "import", "let", "const", "mut"}


def _is_try_keyword(tokens: list[Token], i: int) -> bool:
    if not _is_ident(tokens, i, "try"):
        return False
    if i > 0 and tokens[i - 1].text == ".":
        return False
    # Legacy static separator `Foo::try` (two adjacent colons), NOT `field: try expr`.
    if (
        i >= 2
        and tokens[i - 1].text == ":"
        and tokens[i - 2].text == ":"
        and tokens[i - 2].end == tokens[i - 1].start
    ):
        return False
    if i > 0 and tokens[i - 1].kind == "ident" and tokens[i - 1].text in DECL_BEFORE_TRY:
        return False
    if i + 1 < len(tokens) and tokens[i + 1].text == ":":
        return False
    return True


def _gap_has_comment(text: str, start: int, end: int) -> bool:
    return "//" in text[start:end] or "/*" in text[start:end]


def transform_once(text: str) -> Optional[str]:
    tokens, _ = scan(text)
    for i in range(len(tokens) - 1, -1, -1):
        if not _is_try_keyword(tokens, i):
            continue
        parsed = _parse_unary(text, tokens, i + 1)
        if parsed is None:
            continue
        end_token, needs_parens = parsed
        if end_token <= i + 1:
            continue
        operand_start = tokens[i + 1].start
        operand_end = tokens[end_token - 1].end
        gap = text[tokens[i].end:operand_start]
        prefix = gap.lstrip() if _gap_has_comment(text, tokens[i].end, operand_start) else ""
        operand = text[operand_start:operand_end]
        # Avoid `?` fusing with a trailing `?` into `??` (TOK_QUESTION_QUESTION).
        if operand.endswith("?"):
            needs_parens = True
        body = ("(" + operand + ")" if needs_parens else operand) + "?"
        # Avoid `?` fusing with an immediately following `.` (`?.`) or `?` (`??`).
        if operand_end < len(text) and text[operand_end] in {".", "?"}:
            body = "(" + body + ")"
        replacement = prefix + body
        return text[:tokens[i].start] + replacement + text[operand_end:]
    return None


def transform(text: str) -> str:
    current = text
    while True:
        rewritten = transform_once(current)
        if rewritten is None:
            return current
        current = rewritten


def _iter_files(paths: Iterable[Path], excludes: list[str]) -> Iterable[Path]:
    for path in paths:
        if path.is_dir():
            for candidate in sorted(path.rglob("*")):
                if not candidate.is_file() or candidate.suffix not in SOURCE_SUFFIXES:
                    continue
                rel = candidate.as_posix()
                if any(fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(candidate.name, glob) for glob in excludes):
                    continue
                yield candidate
        elif path.is_file():
            rel = path.as_posix()
            if any(fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(path.name, glob) for glob in excludes):
                continue
            yield path


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="report files that need rewrites")
    mode.add_argument("--write", action="store_true", help="rewrite files in place")
    parser.add_argument("--exclude-glob", action="append", default=[], help="skip matching paths or basenames")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args(argv)

    changed = 0
    for path in _iter_files(args.paths, args.exclude_glob):
        original = path.read_text(encoding="utf-8")
        rewritten = transform(original)
        if rewritten == original:
            continue
        changed += 1
        if args.check:
            print(path)
        else:
            path.write_text(rewritten, encoding="utf-8")
    if args.check and changed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
