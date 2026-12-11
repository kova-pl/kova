"""Create an external caller and map its diagnostics back to the example."""

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from extract import Line, erase_block_docs, lexemes

SOURCE = "_keel_doctest_example.kova"
PACKAGE = re.compile(r"[ \t]*package\b")
PACKAGE_NAME = re.compile(r"(\s*package\s+)([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)")
IMPORT = re.compile(r"\s*(?:lazy\s+)?import\s+([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)")
DECLARATION = re.compile(
    r"(?:pub\s+|comptime\s+|unsafe\s+)*(?:fn|struct|enum|trait|impl|type|const|extern|test|fuzz|bench)\b"
)
MAIN = re.compile(r"(?:pub\s+|comptime\s+)*fn\s+main\s*\(")
MANIFEST_NAME = re.compile(r'\bname\s*:\s*"([A-Za-z_]\w*)"')
MODULE_PATH = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
TOKEN = re.compile(r"\w+|<<=?|>>=?|->|=>|::|\.\.|&&|\|\||\+\+|[=!<>+*/%&|^-]=|[^\s]")
TRAILING_CONTINUATION = {
    "=", ":", ".", "::", "->", "=>", ",", "+", "-", "*", "/", "%", "++",
    "==", "!=", "<", ">", "<=", ">=", "&&", "||", "&", "|", "^", "<<", ">>",
    "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", "..",
    "as", "catch", "orelse",
}
LEADING_CONTINUATION = {"=", ":", ".", "->", "{", "else", "catch", "orelse"}
DECLARATION_PREFIX = {"pub", "comptime", "unsafe"}
NAMED_DECLARATIONS = {"const", "enum", "fn", "impl", "struct", "trait", "type"}


@dataclass(frozen=True)
class Context:
    root: Path | None
    module: str | None
    aliases: tuple[tuple[str, Path], ...]
    standalone: Path | None = None


@lru_cache
def sources_with_block_docs(src):
    sources = {}
    has_block_docs = False
    for path in src.rglob("*.kova"):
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
    if context.standalone is not None:
        original = context.standalone
        # The loader resolves imports relative to both the imported file and
        # the generated caller. Expose siblings in the caller's directory too.
        for sibling in original.parent.iterdir():
            if sibling != original and sibling.name != SOURCE and not sibling.name.startswith(".") and (
                sibling.is_dir() or sibling.suffix in {".kova", ".bmeta"}
            ):
                (directory / sibling.name).symlink_to(sibling)

        mounted = directory / f"{context.module}.kova"
        compatible = erase_block_docs(original.read_text(encoding="utf-8"))
        mounted.write_text(compatible, encoding="utf-8")
        source_paths[mounted] = original
        return source_paths, alias_paths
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
        mounted = directory / f"{alias}.kova"
        if not mounted.exists():
            mounted.symlink_to(shadow if shadow in source_paths else original)
        native = ".".join(relative.with_suffix("").parts)
        alias_paths[alias] = {native}
        alias_paths[native] = {alias}
    return source_paths, alias_paths


def context_for(file, package_root):
    root = package_root or next(
        (parent for parent in file.parents if (parent / "mod.kova").is_file()), None
    )
    if root is None:
        if file.suffix == ".kova":
            module = file.stem
            if not re.fullmatch(r"[A-Za-z_]\w*", module) or module == "std" or file.name == SOURCE:
                module = "_keel_documented"
                while (file.parent / f"{module}.kova").exists():
                    module += "_"
            return Context(None, module, (), file)
        return Context(None, None, ())

    manifest = (root / "mod.kova").read_text(encoding="utf-8")
    match = MANIFEST_NAME.search(manifest)
    name = match[1] if match else None
    src = root / "src"
    native_entry = src / f"{name}.kova" if name else None
    entry = next((p for p in (native_entry, src / "lib.kova", src / "main.kova")
                  if p is not None and p.is_file()), None)
    aliases = []
    if name and entry and entry != native_entry:
        aliases.append((name, entry))

    module = None
    if file.suffix == ".kova" and file.is_relative_to(src):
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
    """Keep physical lines together while their Keel tokens continue a construct."""
    tokens = [TOKEN.findall(text) for text in masked]
    next_tokens = [()] * len(tokens)
    following = ()
    for index in reversed(range(len(tokens))):
        next_tokens[index] = following
        if tokens[index]:
            following = tokens[index]

    start = 0
    depth = 0
    for index, current in enumerate(tokens):
        for token in current:
            if token in {"(", "{", "["}:
                depth += 1
            elif token in {")", "}", "]"}:
                depth = max(depth - 1, 0)
        if depth or not current:
            continue
        following = next_tokens[index]
        if following and (current[-1] in TRAILING_CONTINUATION or following[0] in LEADING_CONTINUATION):
            continue
        if following and continues_declaration(masked[start:index + 1], following[0]):
            continue
        yield lines[start:index + 1], masked[start:index + 1]
        start = index + 1
    if start < len(lines):
        yield lines[start:], masked[start:]


def declaration_start(masked):
    """Skip leading annotations while retaining any declaration on the same line."""
    text = "\n".join(masked).lstrip()
    public = False
    while annotation := re.match(r"(pub\s+)?@\w+\s*", text):
        public |= annotation[1] is not None
        end = annotation.end()
        if text[end:end + 1] == "(":
            depth = 1
            end += 1
            while end < len(text) and depth:
                depth += (text[end] == "(") - (text[end] == ")")
                end += 1
        text = text[end:].lstrip()
    return text, public or bool(re.match(r"pub\b", text))


def continues_declaration(masked, following):
    text, public = declaration_start(masked)
    head = TOKEN.findall(text)
    while head and head[0] in DECLARATION_PREFIX:
        head = head[1:]
    if not head:
        return True
    if head[0] == "extern":
        if "fn" not in head:
            return True
        head = head[head.index("fn"):]
    if len(head) == 1:
        return (head[0] in NAMED_DECLARATIONS or head[0] in {"package", "import", "lazy"}
                or public and head[0] == "let")
    if len(head) == 2 and head[0] in NAMED_DECLARATIONS:
        return following == "[" or (head[0] == "fn" and following == "(")
    return False


def rewrite_package(group, masked, head, caller):
    # The package path may span lines. Replace only the name, keeping all
    # physical lines and their source origins.
    match = PACKAGE_NAME.match(head)
    if match is None:
        return
    offset = len("\n".join(masked)) - len(head)
    first, last = offset + match.start(2), offset + match.end(2)
    cursor = 0
    for index, line in enumerate(group):
        end = cursor + len(line.text)
        if cursor < last and first < end:
            left, right = max(0, first - cursor), min(end, last) - cursor
            replacement = caller if cursor <= first else " " * len(line.text[:right].encode("utf-8"))
            group[index] = Line(line.text[:left] + replacement + line.text[right:], line.location)
        cursor = end + 1


def prepare(lines, caller, module, alias_paths):
    headers = []
    content = []
    declarations = []
    body = []
    imports = set()
    has_main = False
    has_package = False
    for group, masked in sections(lines, masked_source(lines)):
        head, public = declaration_start(masked)
        if PACKAGE.match(head):
            # Use a fresh package identity even if the example spells out a
            # package header. Keep malformed headers for compiler diagnostics.
            rewrite_package(group, masked, head, caller)
            headers.extend(group)
            has_package = True
        elif match := IMPORT.match(head):
            imports.add(re.sub(r"\s", "", match[1]))
            headers.extend(group)
        else:
            content.extend(group)
            if DECLARATION.match(head) or (public and re.match(r"(?:pub\s+)?let\b", head)):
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
