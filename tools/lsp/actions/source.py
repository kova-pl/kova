"""Keel source offsets and the lexical information used by code actions."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from functools import cached_property
import re


class InvalidParams(ValueError):
    """A malformed LSP method parameter."""


def object_param(value, name):
    if not isinstance(value, dict):
        raise InvalidParams(f"{name} must be an object")
    return value


def integer_param(value, name, minimum=-(2**31), maximum=2**31 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise InvalidParams(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def string_param(value, name):
    if not isinstance(value, str) or re.search(r"[\ud800-\udfff]", value):
        raise InvalidParams(f"{name} must be a Unicode string")
    return value


@dataclass(frozen=True, order=True)
class Span:
    start: int
    end: int

    def intersects(self, other):
        if self.start <= other.start:
            return self.start == other.start or other.start < self.end
        return self.start < other.end


def read_range(value):
    def position(point, name):
        point = object_param(point, name)
        return (integer_param(point.get("line"), f"{name}.line", 0),
                integer_param(point.get("character"), f"{name}.character", 0))

    value = object_param(value, "range")
    start = position(value.get("start"), "range.start")
    end = position(value.get("end"), "range.end")
    if end < start:
        raise InvalidParams("range.end precedes range.start")
    return start, end


_LINE_BREAK = re.compile(r"\r\n|[\n\r]")
_ASTRAL = re.compile(r"[\U00010000-\U0010ffff]")


@dataclass(frozen=True)
class Line:
    start: int
    end: int


@dataclass(frozen=True)
class Token:
    text: str
    kind: str
    span: Span
    scope: int
    after_newline: bool


class Document:
    def __init__(self, text):
        self.text = string_param(text, "document text")
        lines = []
        start = 0
        for newline in _LINE_BREAK.finditer(text):
            lines.append(Line(start, newline.start()))
            start = newline.end()
        lines.append(Line(start, len(text)))
        self.lines = tuple(lines)
        self.starts = tuple(line.start for line in lines)
        self.astral = tuple(match.start() for match in _ASTRAL.finditer(text))
        self.surrogate_splits = tuple(offset + index + 1
                                      for index, offset in enumerate(self.astral))

    def line_at(self, offset):
        return bisect_right(self.starts, offset) - 1

    def line_after(self, number):
        return self.starts[number + 1] if number + 1 < len(self.lines) else len(self.text)

    def utf16_units(self, start, end):
        return end - start + bisect_left(self.astral, end) - bisect_left(self.astral, start)

    def offset(self, position):
        number, character = position
        if number >= len(self.lines):
            raise InvalidParams("position line is outside the document")
        line = self.lines[number]
        if character > self.utf16_units(line.start, line.end):
            raise InvalidParams("position character is outside the line")
        units = line.start + bisect_left(self.astral, line.start) + character
        index = bisect_left(self.surrogate_splits, units)
        if index < len(self.surrogate_splits) and self.surrogate_splits[index] == units:
            raise InvalidParams("position splits a UTF-16 surrogate pair")
        return units - index

    def span(self, positions):
        start, end = positions
        return Span(self.offset(start), self.offset(end))

    def lsp_range(self, span):
        def position(offset):
            number = self.line_at(offset)
            line = self.lines[number]
            assert offset <= line.end
            return {"line": number, "character": self.utf16_units(line.start, offset)}

        return {"start": position(span.start), "end": position(span.end)}

    @cached_property
    def tokens(self):
        return tuple(tokenize(self.text))

    @cached_property
    def token_starts(self):
        return tuple(token.span.start for token in self.tokens)

    def tokens_in(self, span):
        first = bisect_left(self.token_starts, span.start)
        last = bisect_left(self.token_starts, span.end)
        return self.tokens[first:last]

    def token_at(self, offset):
        index = bisect_right(self.token_starts, offset) - 1
        if index >= 0 and offset < self.tokens[index].span.end:
            return index
        return None


IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"
_TOKEN = re.compile(
    r"(?P<space>[ \t\r\n]+)"
    r"|(?P<comment>//[^\r\n]*|/\*)"
    r'|(?P<template>(?:f|sql|cmd|log)")'
    r"""|(?P<string>"(?:\\[^\r\n]|[^"\\\r\n])*"?|'(?:\\[^\r\n]|[^'\\\r\n])*'?)"""
    rf"|(?P<word>{IDENTIFIER})"
    r"|(?P<number>[0-9][A-Za-z_0-9]*(?:\.[0-9][A-Za-z_0-9]*)?(?:(?<=[eE])[+-][0-9_]+)?)"
    r"|(?P<punct><<=|>>=|\+\+|::|=>|->|[+*/%&|^!=<>-]=|[^\r\n])"
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
_TEMPLATE_EDGE = re.compile(r'["\\{}\r\n]')


def comment_end(text, match):
    if match.group() != "/*":
        return match.end()
    depth = 1
    for edge in _COMMENT_EDGE.finditer(text, match.end()):
        depth += 1 if edge.group() == "/*" else -1
        if depth == 0:
            return edge.end()
    return len(text)


def template_end(text, start):
    # Template strings and interpolations can nest. Treat them as opaque code
    # action targets while keeping their contents out of the enclosing scope.
    closes = ['"']
    while start < len(text) and closes:
        if closes[-1] == '"':
            edge = _TEMPLATE_EDGE.search(text, start)
            if edge is None:
                return len(text)
            char = edge.group()
            start = edge.end()
            if char == '"':
                closes.pop()
            elif char in "\r\n":
                return edge.start()
            elif char == "\\" and text[start:start + 1] not in ("{", "}", ""):
                start += 1
            elif char in "{}" and text[start:start + 1] == char:
                start += 1
            elif char == "{":
                closes.append("}")
        else:
            token = _TOKEN.match(text, start)
            start = token.end()
            if token.lastgroup == "comment":
                start = comment_end(text, token)
            elif token.lastgroup == "template":
                closes.append('"')
            elif token.group() == "{":
                closes.append("}")
            elif token.group() == "}":
                closes.pop()
    return start


def tokenize(text):
    scopes = [-1]
    offset = 0
    after_newline = False
    while offset < len(text):
        token = _TOKEN.match(text, offset)
        start, offset = token.span()
        kind = token.lastgroup
        if kind == "comment":
            offset = comment_end(text, token)
            continue
        if kind == "space":
            after_newline = after_newline or "\n" in token.group()
            continue
        if kind == "template":
            offset = template_end(text, offset)
        value = text[start:offset]
        if value == "}" and len(scopes) > 1:
            scopes.pop()
        yield Token(value, kind, Span(start, offset), scopes[-1], after_newline)
        after_newline = False
        if value == "{":
            scopes.append(start)
