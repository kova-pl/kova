"""Source coordinates and the token boundaries needed to place hints."""

import re
from bisect import bisect_right
from dataclasses import dataclass


def position(value):
    if not isinstance(value, dict):
        raise ValueError("position must be an object")
    point = (value.get("line"), value.get("character"))
    if any(type(unit) is not int or not 0 <= unit <= 2**31 - 1 for unit in point):
        raise ValueError("position must have non-negative integer line and character")
    return point


def range_positions(value):
    if not isinstance(value, dict):
        raise ValueError("range must be an object")
    start, end = position(value.get("start")), position(value.get("end"))
    if end < start:
        raise ValueError("range end precedes start")
    return start, end


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


class Source:
    def __init__(self, text):
        self.text = text
        self.starts = [0]
        self.ends = []
        for newline in re.finditer(r"\r\n|\r|\n", text):
            self.ends.append(newline.start())
            self.starts.append(newline.end())
        self.ends.append(len(text))

    def offset(self, point):
        line, character = point
        if line >= len(self.starts):
            raise ValueError("position line is outside the document")
        start, end = self.starts[line], self.ends[line]
        units = 0
        for offset in range(start, min(start + character, end)):
            if units == character:
                return offset
            units += 1 + (ord(self.text[offset]) > 0xFFFF)
            if units > character:
                raise ValueError("position splits a UTF-16 surrogate pair")
        if units == character:
            return min(start + character, end)
        raise ValueError("position character is outside the line")

    def point(self, offset):
        line = bisect_right(self.starts, offset) - 1
        return line, utf16_length(self.text[self.starts[line]:offset])

    def offsets(self, points):
        return tuple(self.offset(point) for point in points)


# Quoted literals and comments are kept opaque so their punctuation cannot form
# declarations or split call arguments.
TOKEN = re.compile(
    r"(?P<space>\s+)|(?P<comment>//[^\r\n]*|/\*)|"
    r"""(?P<template>(?:f|sql|cmd|log)")|"""
    r"""(?P<literal>"(?:\\[^\r\n]|[^"\\\r\n])*(?:"|(?=[\r\n]|$))"""
    r"""|'(?:\\[^\r\n]|[^'\\\r\n])*(?:'|(?=[\r\n]|$)))|"""
    r"(?P<word>[A-Za-z_][A-Za-z_0-9]*)|"
    r"(?P<number>0[xXoObB][A-Za-z0-9_]+|[0-9][0-9_]*(?:\.[0-9][0-9_]*)?(?:[eE][+-]?[0-9][0-9_]*)?)|"
    r"(?P<punct>->|=>|\|\||::|==|!=|<=|>=|&&|\.\.|[^\r\n])"
)
BLOCK_COMMENT_EDGE = re.compile(r"/\*|\*/")
DELIMITERS = {"(": ")", "[": "]", "{": "}"}
LINE_END = re.compile(r"[\r\n]")
FORMAT_SPEC = re.compile(r'[^}"]*')


def block_comment_end(source, start):
    """Scan a (possibly nested) /* ... */ block comment to its closing edge."""
    depth = 1
    for edge in BLOCK_COMMENT_EDGE.finditer(source, start):
        depth += 1 if edge.group() == "/*" else -1
        if depth == 0:
            return edge.end()
    return len(source)


def template_end(source, start):
    """Scan one tagged template using Stage-1 interpolation boundaries."""
    newline = LINE_END.search(source, start)
    end = newline.start() if newline else len(source)
    stack = ["template"]
    index = start
    while index < end:
        current = source[index]
        expected = stack[-1]
        if expected == "template":
            if current == '"':
                stack.pop()
                if not stack:
                    return index + 1
            elif current == "\\" or (current in "{}" and source[index:index + 2] == current * 2):
                index += 2
                continue
            elif current == "{":
                stack.append("hole")
            index += 1
            continue
        if expected == "hole" and current == ":" and not source.startswith("::", index):
            index = FORMAT_SPEC.match(source, index + 1, end).end()
            if index == end or source[index] != "}":
                return end
            current = "}"
        if current in DELIMITERS:
            stack.append(DELIMITERS[current])
        elif current in ")]}":
            if current != expected and (expected, current) != ("hole", "}"):
                return end
            stack.pop()
        match = TOKEN.match(source, index, end)
        if match.lastgroup == "comment" and match.group() == "/*":
            index = block_comment_end(source, match.end())
            if index > end:
                newline = LINE_END.search(source, index)
                end = newline.start() if newline else len(source)
            continue
        if match.lastgroup == "template":
            stack.append("template")
        index = match.end()
    return end


@dataclass(frozen=True)
class Token:
    text: str
    kind: str
    start: int
    end: int


class Tokens:
    def __init__(self, source):
        self.items = []
        self.by_byte = {}
        self.pairs = {}
        self.openers = {}
        stack = []
        last_start = byte = 0
        end = 0
        while end < len(source):
            match = TOKEN.match(source, end)
            start, end = match.span()
            kind = match.lastgroup
            if kind == "space":
                continue
            if kind == "comment":
                if match.group() == "/*":
                    end = block_comment_end(source, end)
                continue
            if kind == "template":
                end = template_end(source, end)
                kind = "literal"
            byte += len(source[last_start:start].encode("utf-8"))
            last_start = start
            index = len(self.items)
            self.by_byte[byte] = index
            value = source[start:end]
            self.items.append(Token(value, kind, start, end))
            if value in DELIMITERS:
                stack.append(index)
            elif stack and value == DELIMITERS[self.text(stack[-1])]:
                opening = stack.pop()
                self.pairs[opening] = index
                self.openers[index] = opening

    def text(self, index):
        return self.items[index].text if 0 <= index < len(self.items) else ""

    def parts(self, start, end, pipes=None):
        """Split a delimited list into nonempty half-open token spans."""
        first = index = start
        spans = []
        while index < end:
            if self.text(index) == ",":
                if first < index:
                    spans.append((first, index))
                first = index + 1
            close = self.pairs.get(index, index)
            if pipes and index in pipes:
                close = pipes[index]
            index = close + 1
        if first < end:
            spans.append((first, end))
        return spans

    def binding(self, index):
        previous = index - 1
        if self.text(previous) == "mut":
            previous -= 1
        return self.text(previous) in ("let", "var")

    def declaration_source(self, source):
        """Accept var binding syntax with the current let-only compiler."""
        parts = []
        last = 0
        for index, token in enumerate(self.items):
            if token.text != "var":
                continue
            name = index + 2 if self.text(index + 1) == "mut" else index + 1
            if name >= len(self.items):
                continue
            after = self.pairs.get(name, name) + 1 if self.text(name) == "(" else name + 1
            if not (self.items[name].kind == "word" or self.text(name) == "("):
                continue
            if self.text(after) not in ("=", ":"):
                continue
            previous = self.text(index - 1)
            if previous and previous not in ("{", ";", "}") and not re.search(
                r"[\r\n]", source[self.items[index - 1].end:token.start]
            ):
                continue
            parts.extend((source[last:token.start], "let"))
            last = token.end
        return "".join((*parts, source[last:])) if parts else source
