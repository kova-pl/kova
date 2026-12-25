"""Extract Keel examples and retain the physical origin of each line."""

import json
import re
from bisect import bisect_right
from dataclasses import asdict, dataclass
from pathlib import Path

# Keel block comments nest. Quoted literals must be skipped before looking
# for comment markers, both in the host source and in a generated snippet.
LEXEME = re.compile(r"""//[^\n]*|/\*|"[^"\\\n]*(?:\\[^\n][^"\\\n]*)*"?|'[^'\\\n]*(?:\\[^\n][^'\\\n]*)*'?""")
BLOCK_DELIMITER = re.compile(r"/\*|\*/")
FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
QUOTE = re.compile(r"^ {0,3}>[ \t]?")
LIST_ITEM = re.compile(r"^( {0,3}(?:[-+*]|[0-9]{1,9}[.)]))(?=[ \t]|$)([ \t]*)")
ANNOTATION = re.compile(r"@doctest\b")
OPTION = re.compile(r"""\s*(?:[,;]\s*)?([a-z_]\w*|E\d+)(?:\s*[:=]\s*("(?:\\.|[^"\\])*"|\.?[\w-]+))?""")
FLAGS = {"compile_fail", "should_panic", "no_run", "ignore"}


@dataclass(frozen=True)
class Location:
    file: Path
    line: int
    column: int

    def shifted(self, columns):
        return Location(self.file, self.line, self.column + columns)

    def json(self):
        return dict(asdict(self), file=str(self.file))


@dataclass(frozen=True)
class Line:
    text: str
    location: Location

    def strip_prefix(self, count):
        return Line(self.text[count:], self.location.shifted(len(self.text[:count].encode("utf-8"))))


@dataclass(frozen=True)
class Options:
    mode: str = "run"
    expected: str | None = None
    isolation: str = "domain"


@dataclass
class Example:
    lines: list[Line]
    location: Location
    options: Options
    error: str | None = None


def lexemes(text):
    pos = 0
    while match := LEXEME.search(text, pos):
        pos = match.end()
        token = match[0]
        if token == "/*":
            depth = 1
            while depth:
                delimiter = BLOCK_DELIMITER.search(text, pos)
                if delimiter is None:
                    pos = len(text)
                    break
                pos = delimiter.end()
                depth += 1 if delimiter[0] == "/*" else -1
        yield match.start(), pos, token


def comment_groups(text, file):
    starts = [0, *(match.end() for match in re.finditer("\n", text))]
    group = []
    for start, end, token in lexemes(text):
        if not token.startswith(("///", "//!", "/*")):
            continue
        line = bisect_right(starts, start)
        location = Location(file, line, len(text[starts[line - 1]:start].encode("utf-8")) + 1)
        if token.startswith(("///", "//!")):
            if group and line != group[-1].location.line + 1:
                yield group
                group = []
            content = Line(token, location)
            group.append(content.strip_prefix(4 if token[3:4] == " " else 3))
        elif text.startswith("/**", start):
            if group:
                yield group
                group = []
            if text[start:end] == "/**/":
                continue
            stop = end - 2 if text[end - 2:end] == "*/" else end
            parts = text[start + 3:stop].split("\n")
            block = [Line(parts[0], location.shifted(3))]
            for offset, part in enumerate(parts[1:], 1):
                prefix = re.match(r"[ \t]*\* ?", part)
                block.append(Line(part, Location(file, line + offset, 1)).strip_prefix(
                    prefix.end() if prefix else 0
                ))
            yield block
    if group:
        yield group


def erase_block_docs(text):
    """Blank doc blocks for compilers that only accept line doc comments."""
    parts = []
    cursor = 0
    for start, end, token in lexemes(text):
        if token == "/*" and text.startswith("/**", start):
            parts.append(text[cursor:start])
            parts.append("".join("\n" if ch == "\n" else " " * len(ch.encode("utf-8"))
                                 for ch in text[start:end]))
            cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def annotation_end(info, start):
    if info[start:start + 1] != "(":
        return start
    # The options grammar only nests quoted strings inside the parentheses.
    match = re.match(r"""\((?:[^"()]|"(?:\\.|[^"\\])*")*\)""", info[start:])
    if match is None:
        raise ValueError("unclosed @doctest options")
    return start + match.end()


def parse_options(info):
    options = {}
    pos = 0
    while info[pos:].strip(" ,\t"):
        annotation = re.match(r"[ ,\t]*@doctest\b[ \t]*", info[pos:])
        if annotation:
            start = pos + annotation.end()
            end = annotation_end(info, start)
            if end == start:
                pos = start
                continue
            nested = info[start + 1:end - 1]
            # Keep the same option parser for fence flags and annotation arguments.
            info = info[:pos] + " " + nested + " " + info[end:]
            continue
        match = OPTION.match(info, pos)
        if not match:
            raise ValueError(f"invalid doctest options near {info[pos:].strip()!r}")
        pos = match.end()
        key, value = match.groups()
        if re.fullmatch(r"E\d+", key) and "compile_fail" in options and options["compile_fail"] is None:
            options["compile_fail"] = key
            continue
        if value and value.startswith('"'):
            value = json.loads(value)
        if key in options:
            raise ValueError(f"duplicate doctest option {key!r}")
        if key in FLAGS:
            if value is not None and (key in {"ignore", "no_run"} or not value):
                raise ValueError(f"invalid expectation for {key!r}")
        elif key != "isolation" or value not in {".domain", ".process"}:
            raise ValueError(f"invalid doctest option {key!r}")
        options[key] = value

    modes = sorted(FLAGS.intersection(options))
    if "ignore" in modes:
        mode = "ignore"
    elif len(modes) > 1:
        raise ValueError("conflicting doctest modes: " + ", ".join(modes))
    else:
        mode = modes[0] if modes else "run"
    return Options(mode, options.get(mode), options.get("isolation", ".domain")[1:])


def example_from(lines, opening, info, closed):
    dedent = min((len(line.text) - len(line.text.lstrip(" \t"))
                  for line in lines if line.text.strip()), default=0)
    code = []
    for line in lines:
        line = line.strip_prefix(min(dedent, len(line.text) - len(line.text.lstrip(" \t"))))
        hidden = re.match(r"^([ \t]*)#(?: |$)", line.text)
        if hidden:
            # Keep columns for any indentation preceding the hidden marker.
            prefix = hidden[1]
            line = Line(prefix + line.text[hidden.end():],
                        line.location.shifted(hidden.end() - len(prefix)))
        code.append(line)
    location = code[0].location if code else opening.location
    try:
        options = parse_options(info)
    except ValueError as error:
        return Example(code, location, Options(), str(error))
    return Example(code, location, options, None if closed else "unclosed doctest fence")


def strip_containers(line, containers):
    """Return the remaining content and number of enclosing containers matched."""
    for depth, indent in enumerate(containers):
        if indent is None:
            quote = QUOTE.match(line.text)
            if quote is None:
                return line, depth
            line = line.strip_prefix(quote.end())
        else:
            spaces = len(line.text) - len(line.text.lstrip(" "))
            if spaces < indent and line.text.strip():
                return line, depth
            line = line.strip_prefix(min(spaces, indent))
    return line, len(containers)


def scan_fences(lines):
    index = 0
    pending = ""
    containers = []
    while index < len(lines):
        opening, depth = strip_containers(lines[index], containers)
        index += 1
        if depth != len(containers):
            del containers[depth:]
            pending = ""
        while True:
            if quote := QUOTE.match(opening.text):
                containers.append(None)
                opening = opening.strip_prefix(quote.end())
            elif item := LIST_ITEM.match(opening.text):
                padding = len(item[2])
                width = len(item[1]) + (padding if 1 <= padding <= 4 else 1)
                containers.append(width)
                opening = opening.strip_prefix(width)
            else:
                break
            pending = ""
        stripped = opening.text.strip()
        if ANNOTATION.match(stripped):
            pending = stripped
            continue
        match = FENCE.fullmatch(opening.text)
        if not match:
            if stripped:
                pending = ""
            continue
        indent, marker, info = match.groups()
        if marker[0] == "`" and "`" in info:
            pending = ""
            continue
        info = info.strip()
        keel = re.match(r"keel(?=$|[\s,])", info)
        bare_flag = re.match(r"(?:compile_fail|should_panic|no_run|ignore)\b", info)
        selected = keel or ANNOTATION.match(info) or bare_flag or (pending and not info)
        if keel:
            info = info[keel.end():]
        body = []
        close = re.compile(rf" {{0,3}}{marker[0]}{{{len(marker)},}}[ \t]*")
        closed = False
        while index < len(lines):
            line, depth = strip_containers(lines[index], containers)
            if depth != len(containers):
                break
            index += 1
            if close.fullmatch(line.text):
                closed = True
                break
            body.append(line.strip_prefix(min(len(indent), len(line.text) - len(line.text.lstrip(" ")))))
        if selected:
            yield example_from(body, opening.strip_prefix(len(indent)), pending + " " + info, closed)
        pending = ""


def extract(file, text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if file.suffix == ".kova":
        groups = comment_groups(text, file)
    else:
        groups = [[Line(line, Location(file, number, 1))
                   for number, line in enumerate(text.split("\n"), 1)]]
    for group in groups:
        yield from scan_fences(group)
