"""Create an external caller and map its diagnostics back to the example."""

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from extract import Line, erase_block_docs, lexemes

PACKAGE = re.compile(r"[ \t]*package\b")
PACKAGE_NAME = re.compile(r"(\s*package\s+)([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)")
IMPORT = re.compile(r"\s*(?:lazy\s+)?import\s+([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)")
DECLARATION = re.compile(
    r"(?:pub\s+|comptime\s+|unsafe\s+)*(?:fn|struct|enum|trait|impl|type|const|extern|test|fuzz|bench)\b"
    r"|pub\s+let\b"
)
MAIN = re.compile(r"(?:pub\s+|comptime\s+)*fn\s+main\s*\(")
MANIFEST_NAME = re.compile(r'\bname\s*:\s*"([A-Za-z_]\w*)"')
MODULE_PATH = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


@dataclass(frozen=True)
class Context:
    root: Path | None
    module: str | None
    aliases: tuple[tuple[str, Path], ...]


@lru_cache
def sources_with_block_docs(src):
    sources = {}
    has_block_docs = False
    for path in src.rglob("*.keel"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        compatible = erase_block_docs(text) if "/**" in text else text
        has_block_docs |= compatible != text
        sources[path] = compatible
    return sources if has_block_docs else {}


def mount_sources(context, directory):
    source_paths = {}
    alias_paths = {}
    if context.root is None:
        return source_paths, alias_paths
    src = context.root / "src"
    # Shadow the source tree together so imports between adjusted sources
    # continue to resolve locally. The real manifest and dependencies stay in scope.
    for original, text in sources_with_block_docs(src).items():
        shadow = directory / original.relative_to(src)
        shadow.parent.mkdir(parents=True, exist_ok=True)
        shadow.write_text(text, encoding="utf-8")
        source_paths[shadow] = original
    for alias, original in context.aliases:
        relative = original.relative_to(src)
        shadow = directory / relative
        mounted = directory / f"{alias}.keel"
        if not mounted.exists():
            mounted.symlink_to(shadow if shadow in source_paths else original)
        native = ".".join(relative.with_suffix("").parts)
        alias_paths[alias] = {native}
        alias_paths[native] = {alias}
    return source_paths, alias_paths


def context_for(file, package_root):
    root = package_root or next(
        (parent for parent in file.parents if (parent / "keel.mod").is_file()), None
    )
    if root is None:
        return Context(None, None, ())

    manifest = (root / "keel.mod").read_text(encoding="utf-8")
    match = MANIFEST_NAME.search(manifest)
    name = match[1] if match else None
    src = root / "src"
    native_entry = src / f"{name}.keel" if name else None
    entry = next((p for p in (native_entry, src / "lib.keel", src / "main.keel")
                  if p is not None and p.is_file()), None)
    aliases = []
    if name and entry and entry != native_entry:
        aliases.append((name, entry))

    module = None
    if file.suffix == ".keel" and file.is_relative_to(src):
        module = ".".join(file.relative_to(src).with_suffix("").parts)
        if file == entry and name:
            module = name
    elif entry is not None:
        module = name or entry.stem
    return Context(root, module if module and MODULE_PATH.fullmatch(module) else None, tuple(aliases))


def masked_source(lines):
    text = "\n".join(line.text for line in lines)
    parts = []
    end = 0
    for start, stop, token in lexemes(text):
        parts.append(text[end:start])
        # Leave a placeholder for literals so a line containing one is code.
        replacement = " " if token.startswith("/") else "x"
        parts.append("".join("\n" if ch == "\n" else replacement for ch in text[start:stop]))
        end = stop
    parts.append(text[end:])
    return "".join(parts).split("\n")


@dataclass
class Snippet:
    lines: list[Line | str]

    def text(self):
        return "".join((line.text if isinstance(line, Line) else line) + "\n" for line in self.lines)

    def locate(self, line, column):
        if 1 <= line <= len(self.lines):
            original = self.lines[line - 1]
            if isinstance(original, Line):
                return original.location.shifted(max(column, 1) - 1)
        return None

    def eof(self):
        last = next((line for line in reversed(self.lines) if isinstance(line, Line)), None)
        return last.location.shifted(len(last.text.encode("utf-8"))) if last else None


def sections(lines, masked):
    """Group top-level declarations and statements across balanced delimiters."""
    start = 0
    depth = 0
    for index, text in enumerate(masked):
        for char in text:
            if char in "({[":
                depth += 1
            elif char in ")}]":
                depth = max(depth - 1, 0)
        if depth:
            continue
        if index + 1 < len(masked) and masked[index + 1].lstrip().startswith("{"):
            continue
        first = masked[start].lstrip()
        if first.startswith("@") and all(
            not part.strip() or part.lstrip().startswith("@") for part in masked[start:index + 1]
        ):
            continue
        yield lines[start:index + 1], masked[start:index + 1]
        start = index + 1
    if start < len(lines):
        yield lines[start:], masked[start:]


def declaration_start(masked):
    """Skip leading annotations while retaining any declaration on the same line."""
    text = "\n".join(masked).lstrip()
    while annotation := re.match(r"@\w+[ \t]*", text):
        end = annotation.end()
        if text[end:end + 1] == "(":
            depth = 1
            end += 1
            while end < len(text) and depth:
                depth += (text[end] == "(") - (text[end] == ")")
                end += 1
        text = text[end:].lstrip()
    return text


def prepare(lines, caller, module, alias_paths):
    headers = []
    content = []
    declarations = []
    body = []
    imports = set()
    has_main = False
    has_package = False
    for group, masked in sections(lines, masked_source(lines)):
        head = declaration_start(masked)
        if PACKAGE.match(head):
            # Use a fresh package identity even if the example spells out a
            # package header. Keep malformed headers for compiler diagnostics.
            for index, text in enumerate(masked):
                if match := PACKAGE_NAME.search(text):
                    line = group[index]
                    group[index] = Line(
                        line.text[:match.start(2)] + caller + line.text[match.end(2):],
                        line.location,
                    )
                    break
            headers.extend(group)
            has_package = True
        elif match := IMPORT.match(head):
            imports.add(re.sub(r"\s", "", match[1]))
            headers.extend(group)
        else:
            content.extend(group)
            if DECLARATION.match(head):
                has_main |= bool(MAIN.match(head))
                declarations.extend(group)
            else:
                body.extend(group)

    if not has_package:
        headers.insert(0, f"package {caller}")
    if module and module not in imports and not imports.intersection(alias_paths.get(module, ())):
        headers.append(f"import {module}")
    if has_main:
        return Snippet(headers + content)
    return Snippet(headers + declarations + ["fn main() {"] + body + ["}"])
