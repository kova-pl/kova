"""Produce inlay hints from Keel semantic facts and source token boundaries."""

import re
from dataclasses import dataclass

from source import Tokens


TYPE = 1
PARAMETER = 2


@dataclass(frozen=True)
class Options:
    typeHints: bool = True
    parameterHints: bool = True
    returnTypeHints: bool = True
    skipLiterals: bool = True
    skipTrivial: bool = False


@dataclass(frozen=True)
class Hint:
    offset: int
    kind: int
    label: str
    tooltip: str
    padding_left: bool = False
    padding_right: bool = False

    def key(self):
        return self.offset, self.kind, self.label


def type_hint(offset, type_text):
    return Hint(offset, TYPE, ": " + type_text, "Inferred type: " + type_text)


def type_text(text, tokens, start, end):
    return text[tokens.items[start].start:tokens.items[end - 1].end] if start < end else ""


def signature_parts(text):
    tokens = Tokens(text)
    opening = next((i for i, token in enumerate(tokens.items) if token.text == "fn"), None)
    if opening is None:
        return tokens, [], ""
    opening += 1
    if tokens.text(opening) != "(":
        opening += 1  # Named declaration.
    if tokens.text(opening) == "[" and opening in tokens.pairs:
        opening = tokens.pairs[opening] + 1
    close = tokens.pairs.get(opening)
    if tokens.text(opening) != "(" or close is None:
        return tokens, [], ""
    result = text[tokens.items[close + 1].end:].strip() if tokens.text(close + 1) == "->" else ""
    return tokens, tokens.parts(opening + 1, close), result


def callable_type(text):
    tokens, params, result = signature_parts(text)
    if not result:
        return None
    return [type_text(text, tokens, start, end) for start, end in params], result


def function_parameters(signature):
    tokens, params, _ = signature_parts(signature)
    return [
        (tokens.text(start), type_text(signature, tokens, start + 2, end))
        if tokens.text(start + 1) == ":" else ("", "")
        for start, end in params
    ]


def generic_names(signature):
    tokens = Tokens(signature)
    for index, token in enumerate(tokens.items):
        if token.text == "fn" and tokens.text(index + 2) == "[":
            opening = index + 2
            if opening in tokens.pairs:
                return [tokens.text(start) for start, _ in tokens.parts(opening + 1, tokens.pairs[opening])]
    return []


def closure_headers(tokens):
    headers = {}
    for index, token in enumerate(tokens.items):
        if token.text not in ("|", "||"):
            continue
        if tokens.text(index - 1) not in ("", "=", "(", ",", "return", "{", "move", ":"):
            continue
        if token.text == "||":
            headers[index] = (index, [])
            continue
        params = []
        cursor = index + 1
        while cursor < len(tokens.items) and tokens.items[cursor].kind == "word":
            parameter = cursor
            cursor += 1
            annotated = tokens.text(cursor) == ":"
            if annotated:
                cursor += 1
                while tokens.text(cursor) not in ("", "|", ",", ";", "=", ")", "}"):
                    cursor = tokens.pairs.get(cursor, cursor) + 1
            params.append((parameter, annotated))
            if tokens.text(cursor) == "|":
                headers[index] = (cursor, params)
                break
            if tokens.text(cursor) != ",":
                break
            cursor += 1
    return headers


def should_label(tokens, options, start, end, name):
    while tokens.text(start) == "(" and tokens.pairs.get(start) == end - 1:
        start, end = start + 1, end - 1
    if start >= end:
        return False
    first = tokens.items[start]
    literal = first.kind in ("literal", "number") or first.text in ("true", "false", "null")
    if first.text in ("-", "+") and end == start + 2:
        literal = tokens.items[start + 1].kind == "number"
    if options.skipLiterals and literal and (end - start == 1 or first.text in ("-", "+")):
        return False
    if first.kind == "word" and (end - start) % 2:
        member_path = all(
            tokens.text(i) == "." if (i - start) % 2 else tokens.items[i].kind == "word"
            for i in range(start + 1, end)
        )
        if member_path and (tokens.text(end - 1) == name or (options.skipTrivial and not literal)):
            return False
    return True


class Analysis:
    def __init__(self, source, tokens, report, options):
        self.source = source
        self.tokens = tokens
        self.options = options
        self.hints = {}
        entry = report["files"][0]["path"] if report["files"] else None
        self.symbols = {(item["file"], item["offset"]): item for item in report["symbols"]
                        if item["kind"] == "fn"}
        self.calls = report.get("call_graph", [])
        self.entry = entry
        self.locals = {}
        self.references = {}
        self.local_types = {}
        for item in report["symbols"]:
            index = self.token_index(item, entry)
            if index is not None and item["kind"] == "local":
                self.locals[index] = item["type"]
                self.record_local_type(index, item["type"])
        for item in report["references"]:
            index = self.token_index(item, entry)
            if index is None:
                continue
            self.references[index] = item
            if item["target_kind"] == "local" and item["target_file"] == entry:
                target = self.tokens.by_byte.get(item["target_offset"])
                if target is not None and self.tokens.text(target) == item["target_name"]:
                    self.record_local_type(target, item["type"])

        self.closures = closure_headers(tokens)
        self.pipes = {start: end for start, (end, _) in self.closures.items()}
        self.closure_types = {}

    def token_index(self, item, entry):
        index = self.tokens.by_byte.get(item["offset"])
        if item["file"] == entry and index is not None and self.tokens.text(index) == item["name"]:
            return index
        return None

    def record_local_type(self, index, name):
        if name:
            self.local_types.setdefault(index, set()).add(name)

    def add(self, hint):
        self.hints.setdefault(hint.key(), hint)

    def known_type(self, index):
        values = self.local_types.get(index, ())
        return next(iter(values)) if len(values) == 1 else ""

    def binding_hints(self):
        tokens = self.tokens
        for index, name in self.locals.items():
            if not tokens.binding(index):
                continue
            after = tokens.text(index + 1)
            if after == "=":
                self.hint_binding(index, name)
                self.expect_closure(index + 2, name)
            elif after == ":" and callable_type(name):
                cursor = index + 2
                while tokens.text(cursor) not in ("", "=", ";", "}", "{"):
                    cursor = tokens.pairs.get(cursor, cursor) + 1
                if tokens.text(cursor) == "=":
                    self.expect_closure(cursor + 1, name)
        for index, name in enumerate(tokens.items):
            if name.text not in ("let", "var"):
                continue
            opening = index + 1
            close = tokens.pairs.get(opening)
            if tokens.text(opening) != "(" or close is None or tokens.text(close + 1) != "=":
                continue
            for start, end in tokens.parts(opening + 1, close):
                if tokens.text(start) in ("mut", "move"):
                    start += 1
                if start + 1 == end:
                    self.hint_binding(start, self.known_type(start))

    def hint_binding(self, index, name):
        token = self.tokens.items[index]
        if self.options.typeHints and token.text != "_" and name:
            self.add(type_hint(token.end, name))

    def expect_closure(self, start, name):
        if self.tokens.text(start) == "move":
            start += 1
        if start in self.closures and name:
            expected = callable_type(name)
            if expected:
                self.closure_types[start] = expected

    def closure_hints(self):
        for start, (close, params) in self.closures.items():
            expected, result = self.closure_types.get(start, ([], ""))
            if self.options.typeHints:
                for ordinal, (parameter, annotated) in enumerate(params):
                    token = self.tokens.items[parameter]
                    if annotated or token.text == "_":
                        continue
                    name = self.known_type(parameter)
                    if not name and ordinal < len(expected):
                        name = expected[ordinal]
                    if name:
                        self.add(type_hint(token.end, name))
            if self.options.returnTypeHints and result and result != "void" and self.tokens.text(close + 1) != "->":
                self.add(Hint(self.tokens.items[close].end, TYPE, "-> " + result,
                              "Inferred return type: " + result, padding_left=True))

    def call_arguments(self, index):
        opening = index + 1
        tokens = self.tokens
        if tokens.text(opening) == "[" and opening in tokens.pairs:
            opening = tokens.pairs[opening] + 1
        if tokens.text(opening) != "(" or opening not in tokens.pairs:
            return None
        return opening, tokens.pairs[opening]

    def generic_calls(self):
        # Stage-1 records template invocations in its call graph even when
        # it emits no reference at the callee token.
        symbols = {item["qualified_name"]: item for item in self.symbols.values()}
        candidates = {}
        for call in self.calls:
            caller, callee = symbols.get(call["caller"]), symbols.get(call["callee"])
            if not caller or caller["file"] != self.entry or not callee or call["kind"] != "direct":
                continue
            generics = generic_names(callee["signature"])
            if generics:
                key = call["line"], callee["name"]
                candidates.setdefault(key, []).append((callee, generics))
        if not candidates:
            return
        for index, token in enumerate(self.tokens.items):
            if index in self.references or token.kind != "word" or not self.call_arguments(index):
                continue
            line, _ = self.source.point(token.start)
            matches = candidates.get((line + 1, token.text), ())
            if len(matches) != 1:
                continue
            symbol, generics = matches[0]
            bindings = {}
            opening = index + 1
            if self.tokens.text(opening) == "[":
                explicit = self.tokens.parts(opening + 1, self.tokens.pairs[opening])
                bindings = {
                    name: type_text(self.source.text, self.tokens, start, end)
                    for name, (start, end) in zip(generics, explicit)
                }

            def substitute(match):
                return bindings.get(match[0], match[0])

            fn_type = re.sub(r"\b[A-Za-z_][A-Za-z_0-9]*\b", substitute, symbol["type"])
            yield index, fn_type, symbol, set(generics) - bindings.keys()

    def call_hints(self):
        for index, ref in self.references.items():
            symbol = self.symbols.get((ref["target_file"], ref["target_offset"]))
            self.hint_call(index, ref["type"], symbol)
        for index, fn_type, symbol, unresolved in self.generic_calls():
            self.hint_call(index, fn_type, symbol, unresolved)

    def hint_call(self, index, raw_type, symbol, unresolved=()):
        tokens = self.tokens
        bounds = self.call_arguments(index)
        if not bounds or not raw_type:
            return
        fn_type = callable_type(raw_type)
        parameters = function_parameters(symbol["signature"]) if symbol else []
        opening, close = bounds
        while fn_type:
            types, result = fn_type
            arguments = tokens.parts(opening + 1, close, self.pipes)
            self.argument_hints(index, arguments, types, parameters, unresolved)
            following = tokens.text(close + 1)
            if unresolved and unresolved.intersection(re.findall(r"\w+", result)):
                break
            if self.options.returnTypeHints and following in (".", "[", "(") and result != "void":
                self.add(Hint(tokens.items[close].end, TYPE, ": " + result,
                              "Return type of " + tokens.text(index) + ": " + result))
            if following != "(" or close + 1 not in tokens.pairs:
                break
            fn_type = callable_type(result)
            opening, close = close + 1, tokens.pairs[close + 1]
            parameters = []

    def argument_hints(self, index, arguments, types, parameters, unresolved):
        tokens = self.tokens
        if (tokens.text(index - 1) == "." and parameters and parameters[0][0] == "self"
                and len(arguments) < len(parameters)):
            parameters = parameters[1:]
            types = types[1:]
        named = {name: ordinal for ordinal, (name, _) in enumerate(parameters)}
        for ordinal, (start, end) in enumerate(arguments):
            explicit = tokens.text(start + 1) == ":"
            if explicit:
                ordinal = named.get(tokens.text(start), len(parameters))
                start += 2
            if start >= end:
                continue
            name, declared = parameters[ordinal] if ordinal < len(parameters) else ("", "")
            expected = types[ordinal] if ordinal < len(types) else declared
            if not unresolved or not unresolved.intersection(re.findall(r"\w+", expected)):
                self.expect_closure(start, expected)
            if (self.options.parameterHints and name and name != "_" and not explicit
                    and should_label(tokens, self.options, start, end, name)):
                self.add(Hint(tokens.items[start].start, PARAMETER, name + ":",
                              f"Parameter {name}: {expected} of {tokens.text(index)}",
                              padding_right=True))

    def run(self):
        self.binding_hints()
        self.call_hints()
        self.closure_hints()
        return sorted(self.hints.values(), key=Hint.key)


def hints(source, tokens, report, options):
    return Analysis(source, tokens, report, options).run()
