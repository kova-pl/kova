"""Source coordinates, tokens and workspace paths for the rename server."""

from bisect import bisect_right
from dataclasses import dataclass
import os
from pathlib import Path
import re
from urllib.parse import unquote_to_bytes, urlsplit


class InvalidParams(ValueError):
    """An invalid LSP argument or an edit that cannot be applied safely."""


IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
KEYWORDS = frozenset("""
    _ alignof as assert assert_msg bench break catch comptime const context continue
    defer dyn else enum errdefer extern false fn for fuzz gen if impl import in lazy
    let match move mut new orelse own package ptr_load ptr_store pub ref return select
    Self self sizeof struct test trait true try type unsafe using void while with yield
""".split())


def identifier(word):
    return bool(IDENTIFIER.fullmatch(word)) and word not in KEYWORDS


def file_path(uri):
    if (not isinstance(uri, str) or not uri.lower().startswith("file://")
            or not uri.isascii() or re.search(r"[\x00-\x20\x7f\\?#]|%(?![0-9a-fA-F]{2})", uri)):
        raise InvalidParams("expected an absolute file URI")
    try:
        parsed = urlsplit(uri)
        if (parsed.netloc.lower() not in ("", "localhost") or not parsed.path.startswith("/")
                or parsed.path.startswith("//") or not re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:@/%-]+", parsed.path)):
            raise InvalidParams("expected a local file URI")
        path = unquote_to_bytes(parsed.path).decode("utf-8")
        if "\0" in path or "\\" in path:
            raise InvalidParams("invalid file URI path")
        # Path accepts drive-qualified paths without the URI's leading slash on Windows.
        if os.name == "nt":
            path = path[1:]
        result = Path(path)
        if not result.is_absolute():
            raise InvalidParams("expected an absolute file URI")
        return result.resolve()
    except (ValueError, OSError, RuntimeError) as error:
        if isinstance(error, InvalidParams):
            raise
        raise InvalidParams("invalid file URI path") from error


class Source:
    def __init__(self, text):
        self.text = text
        self.starts = [0]
        self.ends = []
        for match in re.finditer(r"\r\n|\r|\n", text):
            self.ends.append(match.start())
            self.starts.append(match.end())
        self.ends.append(len(text))

    def offset(self, point):
        if not isinstance(point, dict):
            raise InvalidParams("position must contain line and character")
        line, character = point.get("line"), point.get("character")
        if (type(line) is not int or type(character) is not int
                or not 0 <= line < len(self.starts) or character < 0):
            raise InvalidParams("invalid UTF-16 position")
        units = 0
        for offset in range(self.starts[line], self.ends[line]):
            if units == character:
                return offset
            units += 1 + (ord(self.text[offset]) > 0xFFFF)
            if units > character:
                break
        if units == character:
            return self.ends[line]
        raise InvalidParams("position falls outside the line or splits a UTF-16 character")

    def position(self, offset):
        line = bisect_right(self.starts, offset) - 1
        units = len(self.text[self.starts[line]:offset].encode("utf-16-le")) // 2
        return {"line": line, "character": units}

    def span(self, token):
        return {"start": self.position(token.start), "end": self.position(token.end)}


@dataclass(frozen=True)
class Token:
    word: str
    start: int
    end: int
    kind: str = ""


LEXEME = re.compile(
    r"(?P<line>//[^\r\n]*)|(?P<block>/\*)|(?P<newline>\r\n|\r|\n)|(?P<space>[^\S\r\n]+)|"
    r'''(?P<literal>"|')|(?P<word>[A-Za-z_][A-Za-z_0-9]*)|'''
    r"(?P<number>[0-9][A-Za-z_0-9]*(?:\.[0-9][A-Za-z_0-9]*)?)|"
    r"(?P<punctuation>\.\.=|\.\.|::|->|=>|==|!=|<=|>=|&&|\|\||\+\+|\+=|-=|\*=|/=|\S)"
)
COMMENT_BOUNDARY = re.compile(r"/\*|\*/")
TEMPLATE_TAGS = {"f", "sql", "cmd", "log"}


def lex(text):
    tokens = []
    lex_tokens(text, 0, tokens)
    return tokens


def lex_tokens(text, offset, tokens, hole=False):
    closers = []
    while offset < len(text):
        match = LEXEME.match(text, offset)
        kind, end = match.lastgroup, match.end()
        word = match[0]
        if hole and not closers and word in (":", "}"):
            if word == ":":
                spec = re.match(r'[^}"\r\n]*', text[end:])
                return end + spec.end()
            return offset
        if kind == "word" and word in TEMPLATE_TAGS and text[end:end + 1] == '"':
            end = lex_template(text, offset, end + 1, tokens)
        elif kind == "block":
            depth = 1
            for delimiter in COMMENT_BOUNDARY.finditer(text, end):
                depth += 1 if delimiter[0] == "/*" else -1
                if depth == 0:
                    end = delimiter.end()
                    break
            else:
                end = len(text)
            # A newline inside a comment still separates adjacent statements.
            newline = re.search(r"[\r\n]", text[offset:end])
            if newline:
                start = offset + newline.start()
                tokens.append(Token("\n", start, start + 1, "newline"))
        elif kind == "literal":
            quote = word
            while end < len(text) and text[end] not in (quote, "\r", "\n"):
                end += 2 if text[end] == "\\" and end + 1 < len(text) else 1
            if end < len(text) and text[end] == quote:
                end += 1
            tokens.append(Token("<literal>", offset, end, "char" if quote == "'" else "literal"))
        elif kind not in ("space", "line"):
            if hole:
                if word in ("(", "[", "{"):
                    closers.append({"(": ")", "[": "]", "{": "}"}[word])
                elif closers and word == closers[-1]:
                    closers.pop()
            tokens.append(Token("\n" if kind == "newline" else word, offset, end, kind))
        offset = end
    return offset


def lex_template(text, start, offset, tokens):
    # Parenthesize the contained expressions so each hole has an independent token group.
    tokens.append(Token("(", start, offset, "template"))
    while offset < len(text) and text[offset] not in ('"', "\r", "\n"):
        word = text[offset]
        if word == "\\" or word in "{}" and text[offset + 1:offset + 2] == word:
            offset = min(offset + 2, len(text))
        elif word == "{":
            tokens.append(Token("(", offset, offset + 1, "template"))
            offset = lex_tokens(text, offset + 1, tokens, hole=True)
            end = offset + (text[offset:offset + 1] == "}")
            tokens.append(Token(")", offset, end, "template"))
            offset = end
        else:
            offset += 1
    end = offset + (text[offset:offset + 1] == '"')
    tokens.append(Token(")", offset, end, "template"))
    return end
