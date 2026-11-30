"""Deterministic, document-local Keel code actions."""

from dataclasses import dataclass
from functools import cached_property
import json
import re

from .source import IDENTIFIER, Span


KINDS = ("quickfix", "refactor.extract", "refactor.rewrite",
         "source.fixAll", "source.organizeImports")


@dataclass(frozen=True, order=True)
class Edit:
    span: Span
    new_text: str

    def to_lsp(self, document):
        return {"range": document.lsp_range(self.span), "newText": self.new_text}


@dataclass(frozen=True)
class Diagnostic:
    span: Span
    payload: dict


@dataclass(frozen=True)
class Action:
    title: str
    kind: str
    edits: tuple[Edit, ...]
    diagnostics: tuple[Diagnostic, ...] = ()
    preferred: bool = False


_IMPORT = re.compile(
    rf"[ \t]*(?P<lazy>lazy[ \t]+)?import[ \t]+"
    rf"(?P<path>{IDENTIFIER}(?:\.{IDENTIFIER})*)"
    rf"(?P<alias>[ \t]+as[ \t]+{IDENTIFIER})?[ \t]*;?[ \t]*"
)
_IMPORT_MESSAGE = re.compile(r"unused import `([^`]+)`")
_VARIABLE_MESSAGE = re.compile(
    rf"(?:unused variable|variable|cannot assign to immutable binding|"
    rf"cannot assign through immutable variable or field) `({IDENTIFIER})`"
)
_UNDEFINED_MESSAGE = re.compile(rf"undefined (?:variable|identifier) `({IDENTIFIER})`")
_EXPECTED_PUNCTUATION = re.compile(r"expected `([;=,])`(?:[,\s]|$)")
_INTEGER = re.compile(
    r"(?:[0-9][0-9_]*|0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+)"
)
_FLOAT = re.compile(r"[0-9][0-9_]*(?:(?:\.[0-9][0-9_]*)(?:[eE][+-]?[0-9][0-9_]*)?|"
                    r"[eE][+-]?[0-9][0-9_]*)")
_WORD = re.compile(IDENTIFIER)
_LINTS = {"W0101", "W0102", "W0103"}
_ASSIGNMENT = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="}
_ARITHMETIC = {"+", "-", "*", "/", "%"}
_NEWLINE_CONTINUATIONS = {".", "catch", "orelse", "else", ")", "]", ","}


def canonical_json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def matches_kind(kind, only):
    return any(kind == prefix or kind.startswith(prefix + ".") or prefix == ""
               for prefix in only)


def is_one_typo(name, candidate):
    if abs(len(name) - len(candidate)) > 1 or name == candidate:
        return False
    if len(name) == len(candidate):
        mismatches = []
        for index, (a, b) in enumerate(zip(name, candidate)):
            if a != b:
                mismatches.append(index)
                if len(mismatches) > 2:
                    return False
        if len(mismatches) == 1:
            return True
        first, second = mismatches
        return second == first + 1 and name[first:second + 1] == candidate[first:second + 1][::-1]
    short, long = sorted((name, candidate), key=len)
    for index, (a, b) in enumerate(zip(short, long)):
        if a != b:
            return short[index:] == long[index + 1:]
    return True


def initializer_type(tokens):
    if len(tokens) == 1:
        token = tokens[0]
        if token.text in ("true", "false"):
            return "bool"
        if token.kind == "string" and len(token.text) >= 2 and token.text.startswith('"'):
            if re.fullmatch(r'"(?:\\[^\r\n]|[^"\\\r\n])*"', token.text):
                return "String"

    # Limit numeric inference to scalar literals and homogeneous arithmetic.
    kinds = set()
    for index, token in enumerate(tokens):
        if index % 2:
            if token.text not in _ARITHMETIC:
                return None
        elif _INTEGER.fullmatch(token.text):
            kinds.add("i64")
        elif _FLOAT.fullmatch(token.text):
            kinds.add("f64")
        else:
            return None
    if len(tokens) % 2 and len(kinds) == 1:
        return kinds.pop()
    return None


class Actions:
    def __init__(self, document):
        self.document = document

    @cached_property
    def words(self):
        # Include template holes and any other opaque source regions when
        # reserving a fresh name.
        return set(_WORD.findall(self.document.text))

    def code_actions(self, selection, diagnostics, only=None, trigger=1):
        actions = []
        diagnostics = sorted(diagnostics, key=lambda item: (item.span, canonical_json(item.payload)))

        def want(kind):
            return only is None or matches_kind(kind, only)

        if want("quickfix"):
            for diagnostic in diagnostics:
                if selection.intersects(diagnostic.span):
                    fix = self.quick_fix(diagnostic)
                    if fix:
                        actions.append(fix)

        if trigger == 1 or only is not None:
            if want("refactor.extract") or want("refactor.rewrite"):
                actions.extend(action for action in self.refactors(selection) if want(action.kind))

        if only is not None:
            if want("source.fixAll"):
                fix = self.fix_all(diagnostics)
                if fix:
                    actions.append(fix)
            if want("source.organizeImports"):
                edits = tuple(self.organize_imports())
                if edits:
                    actions.append(Action("Organize imports", "source.organizeImports", edits))

        unique = {}
        for action in actions:
            key = (action.kind, action.edits, action.title)
            unique.setdefault(key, action)
        return [unique[key] for key in sorted(unique)]

    def import_at(self, number):
        document = self.document
        line = document.lines[number]
        match = _IMPORT.fullmatch(document.text, line.start, line.end)
        if match:
            tokens = document.tokens_in(Span(line.start, line.end))
            if tokens and tokens[0].scope == -1 and tokens[0].text in ("import", "lazy"):
                return match
        return None

    def quick_fix(self, diagnostic):
        document = self.document
        span = diagnostic.span
        payload = diagnostic.payload
        if payload.get("source", "keelc") != "keelc":
            return None

        def fix(title, edit, preferred=True):
            return Action(title, "quickfix", (edit,), (diagnostic,), preferred)

        code = payload.get("code")
        message = payload["message"]
        if code == "W0101":
            number = document.line_at(span.start)
            statement = self.import_at(number)
            name = _IMPORT_MESSAGE.match(message)
            if statement and name and name[1] == statement["path"]:
                start = statement.start()
                path = Span(*statement.span("path"))
                if span.intersects(path) or start <= span.start < path.start:
                    return fix(f"Remove unused import `{name[1]}`",
                               Edit(Span(start, document.line_after(number)), ""))
            return None

        if code == "E0101":
            expected = _EXPECTED_PUNCTUATION.match(message)
            index = document.token_at(span.start)
            line = document.lines[document.line_at(span.start)]
            if (expected and document.text[span.start:span.start + 1] != expected[1]
                    and (span.start == line.end or (
                        index is not None and document.tokens[index].span.start == span.start))):
                punctuation = expected[1]
                offset = span.start
                while offset > line.start and document.text[offset - 1] in " \t":
                    offset -= 1
                if offset > line.start:
                    replacement = " =" if punctuation == "=" else punctuation
                    if punctuation == "=" and offset == span.start:
                        replacement += " "
                    return fix(f"Insert `{punctuation}`", Edit(Span(offset, offset), replacement))

        if code not in ("W0102", "W0103", "E0203", "E0201"):
            return None
        pattern = _UNDEFINED_MESSAGE if code == "E0201" else _VARIABLE_MESSAGE
        name = pattern.match(message)
        index = document.token_at(span.start)
        if not name or index is None:
            return None
        tokens = document.tokens
        token = tokens[index]
        if token.kind != "word" or token.text != name[1]:
            return None

        if code == "W0102" and message.startswith("unused variable "):
            if (self.is_local(index) and not token.text.startswith("_")
                    and "_" + token.text not in self.words):
                return fix("Prefix unused variable with `_`",
                           Edit(Span(token.span.start, token.span.start), "_"))

        if code == "W0103" and message.startswith("variable ") and "does not need to be mutable" in message:
            if self.is_local(index) and tokens[index - 1].text == "mut":
                start = tokens[index - 1].span.start
                gap = document.text[tokens[index - 1].span.end:token.span.start]
                if gap and not gap.strip(" \t"):
                    return fix("Remove `mut`", Edit(Span(start, token.span.start), ""))

        if code == "E0203" and message.startswith("cannot assign "):
            if index + 1 < len(tokens) and tokens[index + 1].text in _ASSIGNMENT:
                locals_ = self.prior_locals(index)
                binding = locals_.get(token.text)
                if binding is not None and tokens[binding - 1].text == "let":
                    start = tokens[binding].span.start
                    return fix(f"Make `{token.text}` mutable", Edit(Span(start, start), "mut "))

        if code == "E0201":
            locals_ = self.prior_locals(index)
            candidates = [name for name in locals_ if is_one_typo(token.text, name)]
            if token.text not in locals_ and len(candidates) == 1:
                replacement = candidates[0]
                return fix(f"Replace `{token.text}` with `{replacement}`",
                           Edit(token.span, replacement), preferred=False)
        return None

    def is_local(self, index):
        tokens = self.document.tokens
        name = tokens[index]
        if index == 0 or name.scope == -1 or name.kind != "word" or index + 1 == len(tokens):
            return False
        if tokens[index + 1].text not in (":", "="):
            return False
        return tokens[index - 1].text == "let" or (
            index >= 2 and tokens[index - 2].text == "let" and tokens[index - 1].text == "mut"
        )

    def prior_locals(self, index):
        document = self.document
        tokens = document.tokens
        scope = tokens[index].scope
        locals_ = {}
        first = document.token_at(scope) if scope >= 0 else None
        if first is None:
            return locals_

        # A local becomes visible after its initializer. In the immediate
        # block, a semicolon or a newline that ends the statement marks it.
        pending = None
        in_initializer = False
        nesting = 0
        for i in range(first + 1, index + 1):
            token = tokens[i]
            if token.scope != scope:
                continue
            if pending is not None and in_initializer and nesting == 0:
                previous = tokens[i - 1]
                ends_value = previous.kind != "punct" or previous.text in (")", "]", "}")
                ends_line = (ends_value and token.text not in _NEWLINE_CONTINUATIONS
                             and document.line_at(previous.span.end) < document.line_at(token.span.start))
                if token.text == ";" or ends_line:
                    locals_[tokens[pending].text] = pending
                    pending = None
            if i == index:
                break

            if token.text in ("(", "["):
                nesting += 1
            elif token.text in (")", "]"):
                nesting = max(0, nesting - 1)
            elif token.text == "let" and nesting == 0 and tokens[i - 1].text != "if":
                name = i + 2 if tokens[i + 1].text == "mut" else i + 1
                pending = name if name < index and self.is_local(name) else None
                in_initializer = False
                if pending is None:
                    # A pattern can shadow locals this scan cannot recover.
                    locals_.clear()
            elif pending is not None and token.text == "=" and nesting == 0:
                in_initializer = True
        return locals_

    def refactors(self, selection):
        document = self.document
        start_line = document.line_at(selection.start)
        end_line = document.line_at(selection.end)
        for number in range(start_line, end_line + 1):
            line = document.lines[number]
            tokens = document.tokens_in(Span(line.start, line.end))
            if not tokens or tokens[0].text != "let" or tokens[0].scope == -1:
                continue
            indent = document.text[line.start:tokens[0].span.start]
            if indent.strip(" \t"):
                continue
            name_index = 2 if len(tokens) > 1 and tokens[1].text == "mut" else 1
            if len(tokens) < name_index + 3:
                continue
            name, equals = tokens[name_index:name_index + 2]
            if name.kind != "word" or equals.text != "=":
                continue
            end = -1 if tokens[-1].text == ";" else len(tokens)
            expression = tokens[name_index + 2:end]
            inferred = initializer_type(expression)
            if inferred is None:
                continue

            # A physical line can end inside a block comment. Check for a
            # statement boundary in the token stream before rewriting the value.
            if end != -1:
                last = document.token_at(tokens[-1].span.start)
                if last + 1 < len(document.tokens):
                    following = document.tokens[last + 1]
                    if (following.text not in (";", "}")
                            and (not following.after_newline or following.text in _NEWLINE_CONTINUATIONS)):
                        continue

            value = Span(expression[0].span.start, expression[-1].span.end)
            if selection.intersects(Span(name.span.start, value.end)):
                yield Action(f"Add explicit type annotation to `{name.text}`", "refactor.rewrite",
                             (Edit(Span(name.span.end, name.span.end), f": {inferred}"),))
            if inferred == "String" or not selection.start < selection.end:
                continue
            if (selection.start > value.start or selection.end < value.end
                    or document.text[selection.start:value.start].strip(" \t")
                    or document.text[value.end:selection.end].strip(" \t")):
                continue

            local = "extracted"
            suffix = 1
            while local in self.words:
                suffix += 1
                local = f"extracted{suffix}"
            insert = Span(line.start, line.start)
            newline = document.text[line.end:document.line_after(number)] or "\n"
            initializer = document.text[value.start:value.end]
            yield Action("Extract to local binding", "refactor.extract",
                         (Edit(insert, f"{indent}let {local} = {initializer}{newline}"),
                          Edit(value, local)))

    def organize_imports(self):
        document = self.document
        group = []

        def flush():
            if len(group) < 2:
                return None
            start = group[0][1].start
            end = group[-1][1].end + len(group[-1][2])
            sorted_group = sorted(group, key=lambda entry: entry[0])
            replacement = "".join(
                document.text[source.start:source.end] + separator
                for (_, source, _), (_, _, separator) in zip(sorted_group, group)
            )
            if replacement != document.text[start:end]:
                return Edit(Span(start, end), replacement)
            return None

        for number, line in enumerate(document.lines):
            statement = self.import_at(number)
            if statement and not (statement["lazy"] or statement["alias"]):
                # Keep a comment attached to the first import that follows it.
                previous = document.lines[number - 1] if number else None
                if previous is not None:
                    previous_text = document.text[previous.start:previous.end].strip()
                    if previous_text.startswith("//") or previous_text.endswith("*/"):
                        continue
                group.append((statement["path"], line, document.text[line.end:document.line_after(number)]))
            else:
                edit = flush()
                if edit is not None:
                    yield edit
                group.clear()
        edit = flush()
        if edit is not None:
            yield edit

    def fix_all(self, diagnostics):
        available = {}
        for diagnostic in diagnostics:
            if diagnostic.payload.get("code") in _LINTS:
                fix = self.quick_fix(diagnostic)
                if fix:
                    available.setdefault(fix.edits[0], []).append(diagnostic)

        edits = []
        fixed = []
        for edit, linked in sorted(available.items()):
            if edits and (edit.span.start < edits[-1].span.end
                          or edit.span.start == edits[-1].span.start):
                continue
            edits.append(edit)
            fixed.extend(linked)
        if edits:
            return Action("Fix all Keel lint diagnostics", "source.fixAll", tuple(edits), tuple(fixed))
