"""Collect Keel declarations, lexical scopes and member positions from source tokens."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field

from source import identifier, lex


@dataclass(eq=False)
class Scope:
    parent: 'Scope | None' = None
    bindings: dict = field(default_factory=lambda: defaultdict(list))


@dataclass(eq=False)
class Binding:
    path: object
    token: int
    name: str
    kind: str
    scope: Scope
    visible: int = 0
    public: bool = False
    annotation: tuple | None = None
    initializer: int | None = None
    iteration: tuple | None = None
    source_field: int | None = None
    result_type: 'Binding | None' = None
    owner: 'Binding | None' = None
    receiver: int | None = None
    trait: int | None = None
    bounds: tuple = ()
    const_parameters: frozenset | None = None
    members: Scope | None = None
    linked: 'Binding | None' = None
    import_file: object = None

    @property
    def key(self):
        return self.path, self.token


@dataclass
class Import:
    path: list
    alias: int | None
    items: list | None


class Syntax:
    def __init__(self, path, source, replacements):
        self.path = path
        self.source = source
        self.tokens = lex(source.text)
        self.starts = [token.start for token in self.tokens]
        self.words = [replacements.get(i, token.word) for i, token in enumerate(self.tokens)]
        self.groups = {}
        stack = []
        for i, word in enumerate(self.words):
            if word in ("(", "[", "{"):
                stack.append((word, i))
            elif stack and {')': '(', ']': '[', '}': '{'}.get(word) == stack[-1][0]:
                _, start = stack.pop()
                self.groups[start] = i
                self.groups[i] = start
        self.root = Scope()
        self.scopes = [self.root]
        self.context = [self.root] * len(self.words)
        self.declarations = {}
        self.ignored = set()
        self.labels = {}
        self.shorthand = {}
        self.aggregates = {}
        self.inferred_variants = {}
        self.type_tokens = set()
        self.cast_types = set()
        self.cast_arguments = {}
        self.return_types = {}
        self.package = []
        self.imports = []
        self.methods = []
        self.parse(0, len(self.words), self.root)
        for declaration in self.declarations.values():
            if declaration.annotation:
                self.type_tokens.update(range(*declaration.annotation))

    def word(self, i):
        return self.words[i] if 0 <= i < len(self.words) else ""

    def token_at(self, offset):
        i = bisect_right(self.starts, offset) - 1
        if i >= 0 and offset < self.tokens[i].end and identifier(self.word(i)):
            return i
        return None

    def scope(self, parent=None):
        scope = Scope(parent)
        self.scopes.append(scope)
        return scope

    def bind(self, i, kind, scope, **attributes):
        if not identifier(self.word(i)) and not (kind == "param" and self.word(i) == "self"):
            return None
        binding = Binding(self.path, i, self.word(i), kind, scope, **attributes)
        self.declarations[i] = binding
        scope.bindings[binding.name].append(binding)
        return binding

    def next(self, i):
        close = self.groups.get(i, i)
        return max(i, close) + 1

    def top(self, start, end):
        while start < end:
            yield start
            start = self.next(start)

    def skip_lines(self, i):
        while self.word(i) == "\n":
            i += 1
        return i

    def previous(self, i):
        i -= 1
        while self.word(i) == "\n":
            i -= 1
        return i

    def statement(self, start, end, stops=(";", "}", ",")):
        for i in self.top(start, end):
            word = self.word(i)
            if word in stops:
                return i
            if word == "\n":
                prev = self.word(self.previous(i))
                following = self.word(self.skip_lines(i + 1))
                if prev not in ("=", ":", "->", ".", "::", "+", "-", "*", "/", "&&", "||",
                                "as", "in", "=>", "++", "|", "(", "[") and following not in ("else", "catch", "orelse", "."):
                    return i
        return end

    def split(self, start, end, separators=(",",)):
        for i in self.top(start, end):
            word = self.word(i)
            if word in separators and not (word == "\n" and self.word(self.previous(i)) in ("=>", "|")):
                yield self.skip_lines(start), i
                start = i + 1
        if start < end:
            yield self.skip_lines(start), end

    def dotted(self, start):
        parts = []
        while identifier(self.word(start)):
            parts.append(start)
            start += 1
            if self.word(start) not in (".", "::"):
                break
            start = self.skip_lines(start + 1)
        return parts, start

    def parse_import(self, start, end):
        parts, i = self.dotted(start + 1)
        items = None
        if self.word(i) == "{" and i in self.groups:
            close = self.groups[i]
            items = [(a, a + 2 if self.word(a + 1) == "as" else None)
                     for a, b in self.split(i + 1, close) if a < b]
            i = close + 1
        alias = i + 1 if self.word(i) == "as" and identifier(self.word(i + 1)) else None
        if parts:
            self.imports.append(Import(parts, alias, items))
        self.ignored.update(range(start, min(end, i + 2 if alias is not None else i)))
        return i + 2 if alias is not None else i

    def annotation_names(self, i):
        parts, end = self.dotted(i + 1)
        self.ignored.update(parts)
        if self.word(end) == "(" and end in self.groups:
            for a, b in self.split(end + 1, self.groups[end]):
                if a < b and self.word(a + 1) in (":", "="):
                    self.ignored.add(a)
            return self.next(end)
        return end

    def parse(self, start, end, scope, impl=None):
        self.context[start:end] = [scope] * (end - start)
        i = start
        while i < end:
            word = self.word(i)
            next_i = i + 1
            if word == "@":
                next_i = self.annotation_names(i)
            elif scope is self.root and word == "package":
                self.package, next_i = self.dotted(i + 1)
                self.ignored.update(self.package)
            elif scope is self.root and word == "import":
                next_i = self.parse_import(i, end)
            elif word == "fn" and identifier(self.word(i + 1)):
                next_i = self.function(i, end, scope, impl)
            elif scope is self.root and word in ("struct", "enum", "trait", "type", "impl"):
                next_i = self.aggregate(i, end)
            elif word in ("let", "const"):
                next_i = self.local(i, end, scope)
            elif word in ("for", "if", "while", "match", "with", "select"):
                next_i = self.control(i, end, scope)
            elif word == "as":
                next_i = self.primary_type(i + 1, self.cast_types)
            elif (word == "|" and self.word(self.previous(i)) in ("=", "move", "(", ",", "{", "=>", "return", "catch")
                  and any(self.word(j) == "|" for j in self.top(i + 1, self.statement(i + 1, end)))):
                next_i = self.closure(i, end, scope)
            elif word in ("(", "[", "{") and i in self.groups:
                close = self.groups[i]
                prev = self.previous(i)
                if word == "{" and prev == i - 1 and (identifier(self.word(prev)) or self.word(prev) == "]"):
                    self.aggregates[i] = prev
                    self.mark_type_path(prev)
                    self.mark_labels(i, close)
                    self.parse(i + 1, close, scope)
                else:
                    if word == "(" and prev == i - 1 and (identifier(self.word(prev))
                            or self.word(prev) in ("new", "self", ")", "]", "}")):
                        self.ignored.update(self.named_arguments(i, close))
                    self.parse(i + 1, close, self.scope(scope) if word == "{" else scope)
                next_i = close + 1
            i = max(i + 1, next_i)

    def public(self, i):
        j = i - 1
        while self.word(j) in ("pub", "comptime", "extern", "<literal>"):
            if self.word(j) == "pub":
                return True
            j -= 1
        return False

    def generics(self, i, scope, owner=None):
        if self.word(i) != "[" or i not in self.groups:
            return i
        const_parameters = set()
        for position, (a, b) in enumerate(self.split(i + 1, self.groups[i])):
            if a < b:
                const = self.word(a) == "const"
                name = a + const
                bounds = ()
                if const:
                    const_parameters.add(position)
                elif self.word(a + 1) == ":":
                    bounds = tuple(start for start, stop in self.split(a + 2, b, ("+",)) if start < stop)
                    self.type_tokens.update(range(a + 2, b))
                self.bind(name, "const_generic" if const else "generic", scope, bounds=bounds)
        if owner is not None:
            owner.const_parameters = frozenset(const_parameters)
        return self.next(i)

    def parameters(self, start, end, scope, receiver=None):
        for a, b in self.split(start, end):
            while self.word(a) in ("mut", "own", "move", "ref"):
                a += 1
            if a < b:
                annotation = (a + 2, b) if self.word(a + 1) == ":" else None
                self.bind(a, "param", scope, visible=end, annotation=annotation, receiver=receiver)

    def function(self, i, end, scope, impl):
        receiver, trait = impl if impl is not None else (None, None)
        kind = "method" if impl is not None else "fn"
        binding = self.bind(i + 1, kind, self.scope() if impl is not None else scope,
                            public=self.public(i), receiver=receiver, trait=trait)
        if impl is not None:
            self.methods.append(binding)
        inner = self.scope(scope)
        params = self.generics(i + 2, inner)
        if self.word(params) != "(" or params not in self.groups:
            return params
        close = self.groups[params]
        self.parameters(params + 1, close, inner, receiver)
        cursor = close + 1
        finish = self.statement(cursor, end)
        body = next((j for j in self.top(cursor, finish) if self.word(j) == "{"), None)
        if body is None and self.word(self.skip_lines(finish)) == "{":
            body = self.skip_lines(finish)
        header_end = finish if body is None else body
        if self.word(cursor) == "->":
            binding.annotation = (cursor + 1, header_end)
            self.return_types[inner] = cursor + 1
        else:
            self.return_types[inner] = None
        self.context[i + 2:header_end] = [inner] * (header_end - i - 2)
        if body is None or body not in self.groups:
            return header_end
        self.parse(body + 1, self.groups[body], inner)
        return self.next(body)

    def aggregate(self, i, end):
        word = self.word(i)
        if word == "impl":
            header = self.scope(self.root)
            start = self.generics(i + 1, header)
            finish = self.statement(start, end)
            body = next((j for j in self.top(start, finish) if self.word(j) == "{"), None)
            if body is not None and body in self.groups:
                separator = next((j for j in self.top(start, body) if self.word(j) == "for"), None)
                receiver = self.skip_lines(separator + 1) if separator is not None else start
                self.context[i + 1:body] = [header] * (body - i - 1)
                self.type_tokens.update(range(start, body))
                self.parse(body + 1, self.groups[body], header, (receiver, start if separator is not None else None))
                return self.next(body)
            return finish
        symbol = self.bind(i + 1, word, self.root, public=self.public(i))
        if symbol is None:
            return i + 1
        header = self.scope(self.root)
        start = self.generics(i + 2, header, symbol)
        finish = self.statement(start, end)
        body = next((j for j in self.top(start, finish) if self.word(j) == "{"), None)
        header_end = finish if body is None else body
        self.context[i + 2:header_end] = [header] * (header_end - i - 2)
        if word == "type" and self.word(start) == "=":
            symbol.annotation = (start + 1, finish)
            return finish
        if body is None or body not in self.groups:
            return finish
        symbol.members = self.scope()
        close = self.groups[body]
        if word == "trait":
            self.parse(body + 1, close, header, (i + 1, None))
        else:
            self.fields(body + 1, close, symbol, header, word == "enum")
        return close + 1

    def fields(self, start, end, owner, header, variants=False):
        self.context[start:end] = [header] * (end - start)
        i = start
        while i < end:
            if self.word(i) in ("\n", ",", ";"):
                i += 1
                continue
            if self.word(i) == "@":
                i = self.annotation_names(i)
                continue
            name = i + (self.word(i) == "pub")
            stop = self.statement(name, end)
            binding = self.bind(name, "variant" if variants else "field", owner.members,
                                public=self.public(name), owner=owner)
            if binding and variants and self.word(name + 1) == "{" and name + 1 in self.groups:
                binding.members = self.scope()
                self.fields(name + 2, self.groups[name + 1], binding, header)
            elif binding and self.word(name + 1) == ":":
                eq = next((j for j in self.top(name + 2, stop) if self.word(j) == "="), stop)
                binding.annotation = (name + 2, eq)
                if eq < stop:
                    self.parse(eq + 1, stop, header)
            i = max(i + 1, stop + 1)

    def mark_labels(self, opening, closing):
        self.labels.update((i, opening) for i in self.named_arguments(opening, closing))

    def named_arguments(self, opening, closing):
        for a, b in self.split(opening + 1, closing):
            if a < b and identifier(self.word(a)) and self.word(self.skip_lines(a + 1)) == ":":
                yield a

    def mark_type_path(self, end):
        if self.word(end) == "]" and end in self.groups:
            end = self.previous(self.groups[end])
        while identifier(self.word(end)):
            self.type_tokens.add(end)
            dot = self.previous(end)
            if self.word(dot) not in (".", "::"):
                break
            end = self.previous(dot)

    def union_type(self, start, tokens):
        end = self.primary_type(start, tokens)
        while self.word(self.skip_lines(end)) == "|":
            end = self.primary_type(self.skip_lines(end) + 1, tokens)
        return end

    def primary_type(self, start, tokens):
        # The cast operator consumes a primary type, including any nested type syntax.
        i = self.skip_lines(start)
        word = self.word(i)
        if word == "ref":
            inner = self.skip_lines(i + 1)
            following = self.skip_lines(inner + 1)
            next_word = self.word(following)
            frozen = self.word(inner) == "frozen" and (
                identifier(next_word) or next_word in ("void", "ref", "dyn", "own", "fn", "@", "(")
                or next_word == "[" and self.tokens[following].start > self.tokens[inner].end)
            if self.word(inner) == "mut" or frozen:
                inner += 1
            return self.primary_type(inner, tokens)
        if word == "own" and self.word(self.skip_lines(i + 1)) == "dyn":
            return self.primary_type(self.skip_lines(i + 1), tokens)
        if word == "dyn":
            return self.primary_type(i + 1, tokens)
        if word == "void":
            return i + 1
        if word == "[" and i in self.groups:
            inner = self.skip_lines(self.next(i))
            return self.primary_type(inner + (self.word(inner) == "mut"), tokens)
        if word == "(" and i in self.groups:
            self.union_type(i + 1, tokens)
            return self.next(i)
        while self.word(i) == "@":
            i = self.skip_lines(self.annotation_names(i))
        opening = self.skip_lines(i + 1)
        if self.word(i) == "fn" and self.word(opening) == "(" and opening in self.groups:
            for a, _ in self.split(opening + 1, self.groups[opening]):
                while self.word(a) in ("mut", "own"):
                    a = self.skip_lines(a + 1)
                self.union_type(a, tokens)
            following = self.skip_lines(self.next(opening))
            return self.union_type(following + 1, tokens) if self.word(following) == "->" else following
        parts, following = self.dotted(i)
        tokens.update(parts)
        if parts and self.word(following) == "[" and following in self.groups:
            for position, (a, b) in enumerate(self.split(following + 1, self.groups[following])):
                associated = self.word(a + 1) == "="
                if associated:
                    self.ignored.add(a)
                    a += 2
                argument = set()
                if self.skip_lines(self.union_type(a, argument)) == b:
                    tokens.update(argument)
                    if not associated:
                        # A bare name can be a type or a const, depending on the parameter.
                        a = self.skip_lines(a)
                        while self.word(a) == "(" and a in self.groups and self.skip_lines(self.next(a)) == b:
                            a, b = self.skip_lines(a + 1), self.groups[a]
                        names, stop = self.dotted(a)
                        if self.skip_lines(stop) == b:
                            self.cast_arguments.update((name, (parts[-1], position)) for name in names)
            return self.next(following)
        return following

    def pattern(self, start, end, scope, visible, scrutinee=None, iteration=None, source_field=None):
        alternatives = iter(self.split(start, end, ("|",)))
        first = next(alternatives, None)
        if first is None:
            return []
        tokens = self.pattern_atom(*first, scope, visible, scrutinee, iteration, source_field)
        bindings = {self.declarations[i].name: self.declarations[i] for i in tokens}
        for alternative in alternatives:
            other = self.pattern_atom(*alternative, Scope(), visible, scrutinee, iteration, source_field)
            for i in other:
                binding = self.declarations[i]
                if binding.name in bindings:
                    self.declarations[i] = bindings[binding.name]
            tokens.extend(other)
        return tokens

    def pattern_atom(self, start, end, scope, visible, scrutinee, iteration, source_field):
        start = self.skip_lines(start)
        while self.word(start) in ("move", "mut", "ref"):
            start += 1
        if start >= end:
            return []
        prefix = start + (self.word(start) == ".")
        parts, i = self.dotted(prefix)
        if prefix != start and parts and scrutinee is not None:
            self.inferred_variants[parts[0]] = ("value", scrutinee)
        opening = i if self.word(i) in ("{", "(") else start
        if opening in self.groups and self.word(opening) in ("{", "(", "["):
            close = min(self.groups[opening], end)
            if opening == start and self.word(opening) == "(":
                return self.pattern(opening + 1, close, scope, visible, scrutinee, iteration, source_field)
            if self.word(opening) == "{":
                self.aggregates[opening] = self.previous(opening)
                self.mark_type_path(self.previous(opening))
            tokens = []
            for component, (a, b) in enumerate(self.split(opening + 1, close)):
                field_token = None
                if self.word(opening) == "[" and self.word(a) == "..":
                    a += 1
                if self.word(opening) == "{" and a < b and identifier(self.word(a)):
                    field_token = a
                    self.labels[a] = opening
                    if self.word(a + 1) == ":":
                        a += 2
                    else:
                        self.shorthand[a] = opening
                tokens.extend(self.pattern(a, b, scope, visible, source_field=field_token,
                                           iteration=(iteration[0], component) if iteration else None))
            return tokens
        if prefix == start and len(parts) == 1 and self.skip_lines(i) >= end:
            self.bind(start, "local", scope, visible=visible, iteration=iteration, source_field=source_field)
            return [start]
        return []

    def local(self, i, end, scope):
        stop = self.statement(i + 1, end)
        eq = next((j for j in self.top(i + 1, stop) if self.word(j) == "="), stop)
        colon = next((j for j in self.top(i + 1, eq) if self.word(j) == ":"), eq)
        start = i + 1
        while self.word(start) in ("mut", "move"):
            start += 1
        if colon == start + 1:
            self.bind(start, "const" if scope is self.root else "local", scope,
                      visible=0 if scope is self.root else stop, public=self.public(i),
                      annotation=(colon + 1, eq), initializer=self.previous(stop) if eq < stop else None)
        elif eq == start + 1:
            self.bind(start, "const" if scope is self.root else "local", scope,
                      visible=0 if scope is self.root else stop, public=self.public(i),
                      initializer=self.previous(stop) if eq < stop else None)
        else:
            self.pattern(start, colon, scope, stop)
        if eq < stop:
            begin = self.skip_lines(eq + 1)
            if colon < eq and self.word(begin) == "." and identifier(self.word(begin + 1)):
                self.inferred_variants[begin + 1] = ("type", colon + 1)
            self.parse(eq + 1, stop, scope)
        return stop

    def control(self, i, end, scope):
        word = self.word(i)
        finish = self.statement(i + 1, end)
        header = i + 1
        conditional_binding = word in ("if", "while") and self.word(header) == "let"
        if conditional_binding:
            header = next((j + 1 for j in self.top(header + 1, finish) if self.word(j) == "="), header)
        body = next((j for j in self.top(header, finish)
                     if self.word(j) == "{" and not self.handler_block(j)), None)
        if body is None and self.word(self.skip_lines(finish)) == "{":
            body = self.skip_lines(finish)
        if body is None or body not in self.groups:
            return i + 1
        close = self.groups[body]
        inner = self.scope(scope)
        if word == "for" or conditional_binding:
            separator = "in" if word == "for" else "="
            pattern = i + (1 if word == "for" else 2)
            split = next((j for j in self.top(pattern, body) if self.word(j) == separator), body)
            self.pattern(pattern, split, inner, body + 1,
                         scrutinee=self.previous(body) if conditional_binding else None,
                         iteration=(self.previous(body), 0) if word == "for" else None)
            self.parse(split + 1, body, scope)
        else:
            self.parse(i + 1, body, scope)
        if word == "match":
            self.context[body + 1:close] = [scope] * (close - body - 1)
            for a, b in self.split(body + 1, close, (",", "\n", ";")):
                arrow = next((j for j in self.top(a, b) if self.word(j) == "=>"), None)
                if arrow is None:
                    continue
                arm = self.scope(scope)
                guard = next((j for j in self.top(a, arrow) if self.word(j) == "if"), arrow)
                self.pattern(a, guard, arm, guard, scrutinee=self.previous(body))
                self.parse(guard + 1, arrow, arm)
                self.parse(arrow + 1, b, arm)
        else:
            self.parse(body + 1, close, inner)
        return close + 1

    def handler_block(self, opening):
        previous = self.previous(opening)
        if self.word(previous) == "|":
            previous = self.previous(self.previous(self.previous(previous)))
        return self.word(previous) in ("catch", "orelse")

    def closure(self, i, end, scope):
        closing = next(j for j in self.top(i + 1, self.statement(i + 1, end)) if self.word(j) == "|")
        inner = self.scope(scope)
        self.parameters(i + 1, closing, inner)
        start = self.skip_lines(closing + 1)
        finish = self.statement(start, end)
        body = start
        self.return_types[inner] = None
        if self.word(start) == "->":
            body = next((j for j in self.top(start + 1, finish) if self.word(j) == "{"), finish)
            self.return_types[inner] = start + 1
            self.type_tokens.update(range(start + 1, body))
        if self.word(body) == "{" and body in self.groups:
            finish = self.next(body)
            self.context[start:body] = [inner] * (body - start)
            self.parse(body + 1, finish - 1, inner)
        else:
            self.parse(start, finish, inner)
        self.context[i + 1:closing] = [inner] * (closing - i - 1)
        return finish
