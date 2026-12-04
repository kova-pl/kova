#!/usr/bin/env python3
"""Conservative v0.4.2 Keel syntax migration without a compiler dependency.
Usage: migrate_v042_syntax.py {check,apply,report} [FILE_OR_DIRECTORY ...]
The equivalent --check/--apply/--report spellings are accepted. `--report` may
be combined with `--check` to emit deterministic JSON without writing, while
retaining check exit semantics. A positional mode word and an incompatible
mode flag are an error. Directories are walked in lexical order for `.keel`
files. `report` emits deterministic JSON and never writes; `check` exits 1
when a rewrite, ambiguity, or residual retired spelling remains; `apply` exits
1 when an ambiguity or residual spelling remains. Errors, malformed source,
and I/O failures exit 2.
The migrator is a lexer, not a type checker. It protects comments and literal
contents, rewrites token forms whose target is unambiguous from local syntax,
and reports every construct that needs semantic resolution. Existing trivia and
line endings are retained. Writes are atomic; every input is preflighted before
apply replaces any file.
Negative-diagnostic and frozen fixtures are skipped by default. A file is
excluded when one of its directory components is named `fail`, `compile_fail`,
`negative`, `neg`, `reject`, `rejection`, `frozen`, or matches `neg_*`, or when
its basename has an underscore-delimited negative marker such as `_neg_`, `_fail_`,
`_invalid_`, or `_rejection_`. The report lists every skipped path and reason.
"""
import argparse, json, os, re, sys, tempfile
from dataclasses import dataclass, field
from pathlib import Path
VERSION = '0.4.2'
IDENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
NUMBER = re.compile(r'(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|[0-9][0-9_]*(?:\.[0-9][0-9_]*)?(?:[eE][+-]?[0-9_]+)?)')
OPERATORS = (
    '<<=', '>>=', '?.', '??', '->', '=>', '::', '<<', '>>', '==', '!=', '<=',
    '>=', '&&', '||', '++', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=',
    '..=', '..', '.',
)
SINGLE = set('{}()[];,:.?+-*/%&|^!~=<>@')
DELIMITERS = {'(': ')', '[': ']', '{': '}'}
TAGS = {'f', 'sql', 'cmd', 'log'}
DISCOVERY = {'test', 'fuzz', 'bench'}
LEGACY_WORDS = {'orelse'} | DISCOVERY
NEGATIVE_DIRS = {'fail', 'compile_fail', 'negative', 'neg', 'reject', 'rejection', 'frozen'}
NEGATIVE_MARKER = re.compile(
    r'(?:_|^)(?:neg|negative|fail|invalid|reject|rejection|frozen)(?:_|$)',
    re.IGNORECASE)
RULES = ('option_fallback', 'propagation_suffix', 'error_binding', 'select_receive',
         'concatenation', 'associated_access', 'declarations')
class ReviewRequired(ValueError):
    pass
@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    line: int
    column: int
    kind: str = 'symbol'
@dataclass
class Issue:
    rule: str
    status: str
    line: int
    column: int
    length: int
    text: str
    reason: str
    replacement: str | None = None
    def as_json(self):
        record = {
            'rule': self.rule,
            'status': self.status,
            'line': self.line,
            'column': self.column,
            'length': self.length,
            'text': self.text,
            'reason': self.reason,
        }
        if self.replacement is not None:
            record['replacement'] = self.replacement
        return record
@dataclass
class FileResult:
    path: Path
    source: str
    output: str
    issues: list[Issue] = field(default_factory=list)
    error: str | None = None
    excluded: str | None = None
    @property
    def changed(self):
        return (self.error is None and self.excluded is None and
                self.output != self.source)
    @property
    def unresolved(self):
        return self.excluded is None and any(
            issue.status in ('ambiguous', 'residual') for issue in self.issues)
    def as_json(self):
        record = {
            'path': str(self.path),
            'excluded': self.excluded,
            'changed': self.changed,
            'unresolved': self.unresolved,
            'issues': [issue.as_json() for issue in self.issues],
        }
        if self.error is not None:
            record['error'] = self.error
        return record
def _line_column(source, offset):
    line = source.count('\n', 0, offset) + 1
    last = source.rfind('\n', 0, offset)
    return line, offset - last
def comment_end(source, start):
    depth = 1
    i = start + 2
    while i < len(source) and depth:
        if source.startswith('/*', i):
            depth += 1
            i += 2
        elif source.startswith('*/', i):
            depth -= 1
            i += 2
        else:
            i += 1
    if depth:
        raise ReviewRequired('unterminated block comment')
    return i
def only_trivia(source, start, end):
    i = start
    while i < end:
        if source[i].isspace():
            i += 1
        elif source.startswith('//', i):
            newline = source.find('\n', i)
            i = end if newline < 0 or newline > end else newline
        elif source.startswith('/*', i):
            i = comment_end(source, i)
        else:
            return False
    return True
def quoted_end(source, start, template=False):
    """Return the offset after a string, char, or tagged-template token.
    Untagged literals cannot cross a physical line. Tagged templates may cross
    lines only through interpolation holes; their literal text is opaque.
    """
    quote = source[start]
    i = start + 1
    while i < len(source):
        ch = source[i]
        if ch == '\\':
            if i + 1 >= len(source) or source[i + 1] in '\r\n':
                raise ReviewRequired('unterminated quoted literal')
            i += 2
            continue
        if ch == quote:
            return i + 1
        if not template and ch in '\r\n':
            raise ReviewRequired('unterminated quoted literal')
        if template and source[i:i + 2] in ('{{', '}}'):
            i += 2
            continue
        if template and ch == '{':
            i = template_hole_end(source, i + 1)
            continue
        i += 1
    raise ReviewRequired('unterminated quoted literal')
def template_hole_end(source, start):
    delimiters = ['}']
    i = start
    while i < len(source):
        if source.startswith('//', i):
            newline = source.find('\n', i)
            i = len(source) if newline < 0 else newline
            continue
        if source.startswith('/*', i):
            i = comment_end(source, i)
            continue
        ch = source[i]
        if ch in DELIMITERS:
            delimiters.append(DELIMITERS[ch])
            i += 1
        elif ch in DELIMITERS.values():
            if ch != delimiters.pop():
                raise ReviewRequired('unbalanced delimiter in template interpolation')
            i += 1
            if not delimiters:
                return i
        elif ch in ('"', "'"):
            i = quoted_end(source, i)
        else:
            ident = IDENT.match(source, i)
            if ident is None:
                i += 1
                continue
            i = ident.end()
            if ident.group() in TAGS and source[i:i + 1] == '"':
                i = quoted_end(source, i, template=True)
    raise ReviewRequired('unterminated template interpolation')
def lex(source):
    tokens = []
    i = 0
    while i < len(source):
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        if source.startswith('//', i):
            newline = source.find('\n', i)
            i = len(source) if newline < 0 else newline
            continue
        if source.startswith('/*', i):
            i = comment_end(source, i)
            continue
        start = i
        ident = IDENT.match(source, i)
        if ch in '"\'':
            i = quoted_end(source, i)
            kind = 'string' if ch == '"' else 'char'
        elif ident and ident.end() < len(source) and source[ident.end()] == '"' and ident.group() in TAGS:
            i = quoted_end(source, ident.end(), template=True)
            kind = 'template'
        elif ident:
            i = ident.end()
            kind = 'ident'
        else:
            number = NUMBER.match(source, i)
            if number:
                i = number.end()
                kind = 'number'
            else:
                for operator in OPERATORS:
                    if source.startswith(operator, i):
                        i += len(operator)
                        break
                else:
                    if ch in SINGLE:
                        i += 1
                    else:
                        raise ReviewRequired(
                            'unexpected byte at line {} column {}'.format(
                                *_line_column(source, i)))
                kind = 'symbol'
        line, column = _line_column(source, start)
        tokens.append(Token(source[start:i], start, i, line, column, kind))
    return tokens
def pairs(tokens):
    stack = []
    match = {}
    for index, token in enumerate(tokens):
        if token.text in DELIMITERS:
            stack.append((index, token.text))
        elif token.text in DELIMITERS.values():
            if not stack or DELIMITERS[stack[-1][1]] != token.text:
                raise ReviewRequired(
                    'unbalanced delimiters on line {}'.format(token.line))
            start, _ = stack.pop()
            match[start] = index
            match[index] = start
    if stack:
        raise ReviewRequired(
            'unbalanced delimiters on line {}'.format(tokens[stack[-1][0]].line))
    return match
def issue_for(rule, status, token, reason, replacement=None):
    return Issue(rule, status, token.line, token.column,
                 token.end - token.start, token.text, reason, replacement)
def _apply_edits(source, edits):
    if not edits:
        return source
    edits = sorted(edits, key=lambda item: (item[0], item[1], item[2]))
    output = []
    cursor = 0
    for start, end, replacement in edits:
        if start < cursor:
            raise ReviewRequired('overlapping migration edits')
        output.append(source[cursor:start])
        output.append(replacement)
        cursor = end
    output.append(source[cursor:])
    return ''.join(output)
def _safe_identifier(text):
    text = re.sub(r'[^A-Za-z0-9_]', '_', text)
    text = re.sub(r'_+', '_', text).strip('_')
    if not text:
        text = 'migrated'
    if text[0].isdigit():
        text = 't_' + text
    reserved = {'package', 'import', 'pub', 'struct', 'enum', 'trait', 'impl',
                'fn', 'type', 'const', 'comptime', 'let', 'mut', 'move', 'new',
                'return', 'if', 'else', 'match', 'for', 'in', 'while', 'break',
                'continue', 'defer', 'errdefer', 'with', 'select', 'try',
                'catch', 'context', 'extern', 'async', 'unsafe', 'true',
                'false', 'void', 'dyn', 'own', 'ref', 'as', 'using', 'frozen',
                'lazy', 'biased', 'canceled'}
    if text in reserved:
        text += '_test'
    return text
def _string_text(token):
    raw = token.text
    if raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1]
    return raw
def excluded_path(path):
    for part in path.parts[:-1]:
        if part in NEGATIVE_DIRS or part.startswith('neg_'):
            return 'negative fixture directory: {}'.format(part)
    name = path.name[:-5] if path.name.endswith('.keel') else path.name
    if NEGATIVE_MARKER.search(name):
        return 'negative fixture file name'
    return None
def _annotation_close(tokens, matches, index):
    if index + 1 >= len(tokens) or tokens[index + 1].kind != 'ident':
        return None
    cursor = index + 2
    while cursor + 1 < len(tokens) and tokens[cursor].text == '.' and tokens[cursor + 1].kind == 'ident':
        cursor += 2
    if cursor < len(tokens) and tokens[cursor].text == '(':
        return matches.get(cursor)
    return cursor - 1
def _brace_depths(tokens):
    depth = 0
    depths = []
    for token in tokens:
        depths.append(depth)
        if token.text == '{':
            depth += 1
        elif token.text == '}':
            depth -= 1
    return depths
def _delimiter_context(tokens):
    stack = []
    depths = []
    parents = []
    for index, token in enumerate(tokens):
        depths.append(len(stack))
        parents.append(stack[-1] if stack else None)
        if token.text in DELIMITERS:
            stack.append(index)
        elif token.text in DELIMITERS.values():
            stack.pop()
    return depths, parents
def _contains_comment(source, start, end):
    text = source[start:end]
    return '//' in text or '/*' in text
def _line_indent(source, offset):
    line_start = source.rfind('\n', 0, offset) + 1
    cursor = line_start
    while cursor < len(source) and source[cursor] in ' \t':
        cursor += 1
    return source[line_start:cursor]
def _line_break(source, offset):
    newline = source.find('\n', offset)
    if newline < 0:
        newline = source.rfind('\n', 0, offset)
    return '\r\n' if newline > 0 and source[newline - 1] == '\r' else '\n'
def _function_parameters(tokens, matches):
    parameters = {}
    for index, token in enumerate(tokens):
        if token.text != 'fn' or index + 2 >= len(tokens):
            continue
        if tokens[index + 1].kind != 'ident' or tokens[index + 1].text in ('mut', 'move'):
            continue
        opening = index + 2
        if tokens[opening].text == '[':
            opening = matches[opening] + 1
        if opening >= len(tokens) or tokens[opening].text != '(':
            continue
        cursor = matches[opening] + 1
        if cursor < len(tokens) and tokens[cursor].text == '->':
            cursor += 1
            while cursor < len(tokens):
                word = tokens[cursor].text
                if word in ('{', ';', '}', 'fn', 'extern', 'let', 'const', '@',
                            'pub', 'type', 'struct', 'enum', 'trait', 'impl', 'import'):
                    break
                if word in ('(', '['):
                    cursor = matches[cursor]
                cursor += 1
        if cursor < len(tokens) and tokens[cursor].text == '{':
            parameters[cursor] = opening
    return parameters
def _declaration_spans(tokens, matches, depths, keyword, name_offset=1):
    spans = []
    for index, token in enumerate(tokens):
        if token.kind != 'ident' or token.text != keyword or depths[index] != 0:
            continue
        name_index = index + name_offset
        name = tokens[name_index] if name_index < len(tokens) else None
        if name is None or name.kind != 'ident':
            continue
        cursor = name_index + 1
        while cursor < len(tokens) and tokens[cursor].text in ('[', '(', '<'):
            close = matches.get(cursor)
            if close is None:
                break
            cursor = close + 1
        if cursor < len(tokens) and tokens[cursor].text == '{':
            close = matches.get(cursor)
            if close is not None:
                spans.append((name.text, tokens[cursor].start,
                              tokens[close].end))
    return spans
class Migration:
    def __init__(self, source):
        self.source = source
        self.tokens = lex(source)
        self.pairs = pairs(self.tokens)
        self.depths, self.parents = _delimiter_context(self.tokens)
        self.function_parameters = _function_parameters(self.tokens, self.pairs)
        self.type_spans = []
        for kind in ('struct', 'enum', 'trait'):
            self.type_spans.extend(_declaration_spans(self.tokens, self.pairs, self.depths, kind))
        self.identifiers = {}
        for index, token in enumerate(self.tokens):
            if token.kind == 'ident':
                self.identifiers.setdefault(token.text, []).append(index)
        self.guard_payload_index = 0
        self.import_aliases = self._import_aliases()
        self.issues = []
        self.edits = []
    def note(self, issue):
        self.issues.append(issue)
    def edit(self, start, end, replacement):
        self.edits.append((start, end, replacement))
    def previous_token(self, index):
        return self.tokens[index - 1] if index else None
    def next_token(self, index):
        return self.tokens[index + 1] if index + 1 < len(self.tokens) else None
    def has_token_between(self, start, end):
        return any(start < token.start < end for token in self.tokens)
    def _binder_trivia(self, start, end):
        return _contains_comment(self.source, start, end)
    def run(self):
        self._declarations()
        self._recovery_bindings()
        self._select_bindings()
        self._declaration_layout()
        self._extern_abi()
        self._associated_access()
        self._concatenation()
        self._fallbacks()
        self._suffixes()
        output = _apply_edits(self.source, self.edits)
        self._verify(output)
        self.issues.sort(key=lambda item: (item.line, item.column, item.rule,
                                           item.status, item.text))
        return output, self.issues
    def _verify(self, output):
        try:
            output_tokens = lex(output)
        except ReviewRequired as exc:
            raise ReviewRequired(
                'rewritten source became malformed: {}'.format(exc)) from exc
        if self.tokens and not output_tokens:
            raise ReviewRequired('rewritten source lost its tokens')
        if output == self.source:
            return
        for index, token in enumerate(output_tokens):
            if token.kind != 'ident':
                continue
            if token.text == 'orelse':
                self.note(issue_for('residual', 'residual', token,
                                    'retired spelling remains after migration'))
            elif token.text == 'extern':
                following = output_tokens[index + 1] if index + 1 < len(output_tokens) else None
                if following is not None and following.kind == 'string' and following.text == '"c"':
                    self.note(issue_for('residual', 'residual', following,
                                        'lowercase C ABI spelling remains after migration'))
    def _declarations(self):
        used = self._declared_names()
        converted = []
        brace_depths = _brace_depths(self.tokens)
        for index, token in enumerate(self.tokens):
            if brace_depths[index] != 0:
                continue
            if any(start <= token.start < end for start, end in converted):
                continue
            if token.kind != 'ident' or token.text not in DISCOVERY:
                continue
            previous = self.previous_token(index)
            if previous is not None and previous.text in ('.', '::', 'fn', '@'):
                continue
            if previous is not None:
                if previous.text in (';', '}'):
                    pass
                elif previous.line >= token.line or not only_trivia(
                        self.source, previous.end, token.start):
                    continue
            dot = self.tokens[index + 1] if index + 1 < len(self.tokens) else None
            if dot is not None and dot.text == '.':
                modifier = self.tokens[index + 2] if index + 2 < len(self.tokens) else None
                if modifier is None or modifier.text != 'sim':
                    continue
                name_index = index + 3
                kind = 'test.sim'
                body_index = name_index + 1
            else:
                name_index = index + 1
                kind = token.text
                body_index = name_index + 1
            name = self.tokens[name_index] if name_index < len(self.tokens) else None
            if name is None or name.kind != 'string':
                self.note(issue_for('declarations', 'ambiguous', token,
                                    'legacy discovery declaration needs a quoted display name'))
                continue
            body = self.tokens[body_index] if body_index < len(self.tokens) else None
            if body is None or body.text != '{':
                self.note(issue_for('declarations', 'ambiguous', token,
                                    'legacy discovery declaration lacks a braced body'))
                continue
            close = self.pairs.get(body_index)
            if close is None:
                continue
            display = _string_text(name)
            base = _safe_identifier(display)
            function = base
            suffix = 2
            while function in used:
                function = '{}_{}'.format(base, suffix)
                suffix += 1
            used.add(function)
            indent = _line_indent(self.source, token.start)
            annotation = '@{}({})'.format(kind, name.text)
            header_end = token.end
            if kind == 'test.sim':
                self.edit(token.start, token.start, '@')
                for left, right in ((token, dot), (dot, modifier)):
                    if not _contains_comment(self.source, left.end, right.start):
                        self.edit(left.end, right.start, '')
                self.edit(modifier.end, modifier.end, '(')
                header_end = modifier.end
            else:
                self.edit(token.start, token.end, '@{}('.format(kind))
            if not _contains_comment(self.source, header_end, name.start):
                self.edit(header_end, name.start, '')
            self.edit(name.start, name.end,
                      '{}){}{}fn {}'.format(name.text, _line_break(self.source, name.end),
                                             indent, function))
            self.note(issue_for('declarations', 'rewrite', token,
                                'legacy discovery block becomes an annotated named function',
                                annotation))
            converted.append((token.start, self.tokens[close].end))
    def _declared_names(self):
        names = set()
        for index, token in enumerate(self.tokens):
            following = self.next_token(index)
            if (token.kind == 'ident' and token.text in (
                    'fn', 'struct', 'enum', 'trait', 'type', 'const') and
                    following is not None and following.kind == 'ident'):
                names.add(following.text)
            elif (token.kind == 'ident' and token.text == 'import' and
                  following is not None and following.kind == 'ident'):
                names.add(following.text)
                cursor = index + 2
                if cursor < len(self.tokens) and self.tokens[cursor].text == 'as' \
                        and cursor + 1 < len(self.tokens):
                    alias = self.tokens[cursor + 1]
                    if alias.kind == 'ident':
                        names.add(alias.text)
        return names
    def _recovery_bindings(self):
        for index, token in enumerate(self.tokens):
            if token.kind != 'ident' or token.text != 'catch':
                continue
            pipe = self.next_token(index)
            if pipe is None or pipe.text != '|':
                continue
            name = self.next_token(index + 1)
            close = self.next_token(index + 2)
            if name is None or close is None or close.text != '|' or name.kind != 'ident':
                self.note(issue_for('error_binding', 'ambiguous', token,
                                    'legacy catch binding is not a single identifier'))
                continue
            handler = self.next_token(index + 3)
            if handler is None:
                self.note(issue_for('error_binding', 'ambiguous', token,
                                    'legacy catch binding has no handler'))
                continue
            close_handler = None
            if handler.text != '{':
                close_handler = self._catch_handler_end(index + 4)
                if close_handler is None:
                    self.note(issue_for('error_binding', 'ambiguous', token,
                                        'expression catch handler boundary requires review'))
                    continue
            replacement = 'catch' if name.text == '_' else 'catch ' + name.text
            if self._binder_trivia(token.end, close.start) or token.line != close.line:
                separator = ' ' if token.end == pipe.start and pipe.end == name.start else ''
                self.edit(pipe.start, pipe.end, separator if name.text != '_' else '')
                self.edit(close.start, close.end, '')
                if name.text == '_':
                    self.edit(name.start, name.end, '')
            else:
                self.edit(token.start, close.end, replacement)
            if close_handler is not None:
                handler_end = self.tokens[close_handler - 1].end
                separator = ' ' if close.end == handler.start and name.text != '_' else ''
                self.edit(handler.start, handler.start, separator + '{ ')
                self.edit(handler_end, handler_end, ' }')
                replacement += ' { ... }'
            self.note(issue_for('error_binding', 'rewrite', token,
                                'legacy catch binding uses pipe delimiters',
                                replacement))
    def _catch_handler_end(self, start):
        """Recognize an operand with postfix steps and ordinary binary operators."""
        binary = {'+', '-', '*', '/', '%', '++', '&', '|', '^', '<<', '>>',
                  '<', '<=', '>', '>=', '==', '!=', '&&', '||'}
        operand = True
        cursor = start
        while cursor < len(self.tokens):
            token = self.tokens[cursor]
            if operand:
                if token.text in ('-', '+', '!', '~', '*', '&', 'try'):
                    cursor += 1
                    continue
                if token.text in ('(', '['):
                    cursor = self.pairs[cursor]
                elif (not self._operand_end(token) or token.text in
                      (')', ']', '}', 'if', 'match', 'select', 'unsafe', 'new', 'with',
                       'let', 'return', 'break', 'continue', 'defer', 'errdefer')):
                    return None
                operand = False
            elif token.text in ('.', '?.', '::'):
                member = self.next_token(cursor)
                if member is None or member.kind != 'ident':
                    return None
                cursor += 1
            elif token.text in ('(', '['):
                if self._line_between(self.tokens[cursor - 1], token):
                    return None
                cursor = self.pairs[cursor]
            elif token.text == '?':
                pass
            elif token.text in ('as', '{'):
                return None
            elif (token.text in (')', ']', '}', ',', ';', 'catch', 'orelse', '??', 'else')
                  or self._line_between(self.tokens[cursor - 1], token)):
                break
            elif token.text in binary:
                operand = True
            else:
                return None
            cursor += 1
        return None if operand else cursor
    def _line_between(self, left, right):
        return '\n' in self.source[left.end:right.start]
    def _select_bindings(self):
        for index, token in enumerate(self.tokens):
            if token.text != '=>' or token.kind != 'symbol':
                continue
            if not self._inside_select_arm(index):
                continue
            pipe = self.next_token(index)
            name = self.next_token(index + 1)
            close = self.next_token(index + 2)
            if pipe is None or pipe.text != '|':
                continue
            if name is None or close is None or close.text != '|' or name.kind != 'ident':
                self.note(issue_for('select_receive', 'ambiguous', token,
                                    'legacy select binding is not a single identifier'))
                continue
            opening = self._select_receiver(index)
            if opening is None:
                self.note(issue_for('select_receive', 'ambiguous', token,
                                    'legacy select binding is not on a recv arm'))
                continue
            operation = self.tokens[opening - 1]
            before_operation = self.previous_token(opening - 1)
            if before_operation is not None and before_operation.text == '=':
                self.note(issue_for('select_receive', 'ambiguous', token,
                                    'receive arm already has a binding before `recv`'))
                continue
            if name.text != '_':
                self.edit(operation.start, operation.start, name.text + ' = ')
            if self._binder_trivia(pipe.start, close.start) or pipe.line != close.line:
                for binder in (pipe, name, close):
                    self.edit(binder.start, binder.end, '')
            else:
                binder_start = pipe.start
                while binder_start > self.tokens[index].end and self.source[binder_start - 1] in ' \t':
                    binder_start -= 1
                binder_end = close.end
                while binder_end < len(self.source) and self.source[binder_end] in ' \t':
                    binder_end += 1
                self.edit(binder_start, binder_end, ' ')
            self.note(issue_for('select_receive', 'rewrite', token,
                                'legacy receive binding is retired; the receive result is the arm value',
                                '{} = recv(...) =>'.format(name.text)))
    def _inside_select_arm(self, index):
        opening = self.parents[index]
        if opening is None or self.tokens[opening].text != '{':
            return False
        keyword = self.previous_token(opening)
        if keyword is not None and keyword.text == 'biased':
            keyword = self.previous_token(opening - 1)
        return keyword is not None and keyword.text == 'select'
    def _select_receiver(self, index):
        close = self.previous_token(index)
        if close is None or close.text != ')':
            return None
        opening = self.pairs.get(index - 1)
        if opening is None:
            return None
        operation = self.tokens[opening - 1] if opening else None
        if operation is None or operation.text != 'recv' or operation.kind != 'ident':
            return None
        return opening
    def _declaration_layout(self):
        visited = set()
        for index, token in enumerate(self.tokens):
            if token.text != '@' or index in visited:
                continue
            stack = []
            cursor = index
            while cursor < len(self.tokens) and self.tokens[cursor].text == '@':
                close = _annotation_close(self.tokens, self.pairs, cursor)
                if close is None:
                    break
                visited.add(cursor)
                stack.append((self.tokens[cursor + 1], close))
                cursor = close + 1
            if (cursor >= len(self.tokens) or self.tokens[cursor].kind != 'ident'
                    or not any(name.text in DISCOVERY for name, _ in stack)):
                continue
            indent = _line_indent(self.source, token.start)
            for name, close in stack:
                end = self.tokens[close].end
                subject = self.tokens[close + 1]
                gap = self.source[end:subject.start]
                if '\n' in gap or '\r' in gap:
                    continue
                split = end + len(gap.rstrip(' \t'))
                self.edit(split, subject.start, _line_break(self.source, end) + indent)
                self.note(issue_for('declarations', 'rewrite', name,
                                    'annotation must occupy its own line', '@' + name.text))
    def _extern_abi(self):
        for index, token in enumerate(self.tokens):
            if token.kind != 'ident' or token.text != 'extern':
                continue
            abi = self.next_token(index)
            if abi is None or abi.kind != 'string' or abi.text != '"c"':
                continue
            self.edit(abi.start + 1, abi.end - 1, 'C')
            self.note(issue_for('declarations', 'rewrite', abi,
                                'C ABI spelling uses uppercase `C`', '"C"'))
    def _associated_access(self):
        for index, token in enumerate(self.tokens):
            if token.text != '::' or token.kind != 'symbol':
                continue
            left = self.previous_token(index)
            right = self.next_token(index)
            if left is None or right is None or left.kind != 'ident' or right.kind != 'ident':
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'legacy associated access lacks identifier operands'))
                continue
            if left.text in ('crate', 'self', 'super'):
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'module path requires import and binding resolution'))
                continue
            imported = left.text in self.import_aliases
            if not imported and self._enclosing_span(left.start, self.type_spans):
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'associated access receiver resolves inside a non-type scope'))
                continue
            candidates = [span for span in self.type_spans if span[0] == left.text]
            if len(candidates) != 1:
                if not imported or candidates:
                    self.note(issue_for('associated_access', 'ambiguous', token,
                                        'associated access requires unique symbol resolution'))
                    continue
                span = None
            else:
                span = candidates[0]
            if span is not None and span[1] <= left.start < span[2]:
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'associated access receiver resolves inside a type declaration'))
                continue
            before_left = self.tokens[index - 2] if index >= 2 else None
            if before_left is not None and before_left.text in ('.', '?.', '::'):
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'dotted receiver requires resolution before associated access'))
                continue
            if self._binding_at(index - 1, include_outer=True) is not None:
                self.note(issue_for('associated_access', 'ambiguous', token,
                                    'associated access receiver name is shadowed in scope'))
                continue
            self.edit(token.start, token.end, '.')
            self.note(issue_for('associated_access', 'rewrite', token,
                                'legacy namespace separator has a unique local type prefix',
                                '.'))
    def _import_aliases(self):
        aliases = set()
        for index, token in enumerate(self.tokens):
            if token.kind != 'ident' or token.text != 'import' or self.depths[index] != 0:
                continue
            name = self.next_token(index)
            if name is None or name.kind != 'ident':
                continue
            following = self.next_token(index + 1)
            if following is not None and following.text == 'as':
                alias = self.next_token(index + 2)
                if alias is not None and alias.kind == 'ident':
                    aliases.add(alias.text)
                    continue
            aliases.add(name.text)
        return aliases
    def _enclosing_span(self, offset, spans):
        for name, start, end in spans:
            if start <= offset < end:
                return name
        return None
    def _concatenation(self):
        for index, token in enumerate(self.tokens):
            if token.text != '++' or token.kind != 'symbol':
                continue
            left = self.previous_token(index)
            right = self.next_token(index)
            if left is None or right is None:
                self.note(issue_for('concatenation', 'ambiguous', token,
                                    '`++` lacks both operands'))
                continue
            if not (self._operand_end(left) and self._operand_start(right)):
                self.note(issue_for('concatenation', 'ambiguous', token,
                                    '`++` operands are not adjacent expressions'))
                continue
            left_kind = self._concat_operand_kind(index - 1, left=True)
            right_kind = self._concat_operand_kind(index + 1, left=False)
            if left_kind == right_kind == 'string':
                self._replace_concatenation(index)
                continue
            if 'slice' in (left_kind, right_kind):
                self.note(issue_for('concatenation', 'ambiguous', token,
                                    'slice `++` migrates to `.concat()`'))
                continue
            self.note(issue_for('concatenation', 'ambiguous', token,
                                '`++` operand type requires String/slice resolution'))
    def _replace_concatenation(self, index):
        token = self.tokens[index]
        left_plus = token.start > 0 and self.source[token.start - 1] == '+'
        right_plus = token.end < len(self.source) and self.source[token.end] == '+'
        replacement = (' ' if left_plus else '') + '+'
        replacement += ' ' if right_plus else ''
        self.edit(token.start, token.end, replacement)
        self.note(issue_for('concatenation', 'rewrite', token,
                            'String concatenation uses `+`', replacement))
    def _concat_operand_kind(self, index, *, left):
        token = self.tokens[index]
        if left:
            adjacent = self.previous_token(index)
            qualifiers = {'.', '?.', '::', 'as', 'try', 'move', 'ref', '*', '&', '!', '~'}
        else:
            adjacent = self.next_token(index)
            qualifiers = {'.', '?.', '::', 'as', '(', '[', '?', '{'}
        if adjacent is not None and adjacent.text in qualifiers:
            return None
        if token.kind == 'string' or (token.kind == 'template' and token.text.startswith('f"')):
            return 'string'
        return self._binding_at(index)
    def _operand_end(self, token):
        return token.kind in ('ident', 'number', 'string', 'char', 'template') or \
            token.text in (')', ']', '}')
    def _operand_start(self, token):
        return token.kind in ('ident', 'number', 'string', 'char', 'template') or \
            token.text in ('(', '[')
    def _binding_at(self, use, *, include_outer=False):
        # Infer operand types from this block only. For associated access, a
        # binding in any enclosing block is also evidence of possible shadowing.
        scopes = {None}
        parameters = set()
        containers = set()
        scope = self.parents[use]
        while scope is not None:
            containers.add(scope)
            if self.tokens[scope].text == '{':
                if not include_outer:
                    scopes.clear()
                scopes.add(scope)
                if scope in self.function_parameters:
                    parameters.add(self.function_parameters[scope])
                if not include_outer:
                    break
            scope = self.parents[scope]
        type_parameters = {self.pairs[opening - 1] for opening in parameters
                           if self.tokens[opening - 1].text == ']'}
        string_type_shadowed = type_parameters and any(
            self.parents[index] in type_parameters for index in self.identifiers.get('String', ()))
        binding_context = scopes | containers
        for index in reversed(self.identifiers.get(self.tokens[use].text, ())):
            if index >= use:
                continue
            following = self.next_token(index)
            if following is None:
                continue
            previous = self.previous_token(index)
            if previous is not None and previous.text in ('mut', 'move'):
                previous = self.previous_token(index - 1)
            parent = self.parents[index]
            if parent in parameters and previous is not None and previous.text in ('(', ','):
                kind = self._declared_binding_kind(index) if following.text == ':' else None
                return 'unknown' if string_type_shadowed and kind == 'string' else kind or 'unknown'
            if parent in type_parameters:
                return 'unknown'
            if parent in scopes and previous is not None and previous.text in ('let', 'const'):
                kind = self._local_binding_kind(index, use) if not include_outer else None
                return 'unknown' if string_type_shadowed and kind == 'string' else kind or 'unknown'
            if parent in binding_context and (following.text in ('=', '=>', 'in', '|') or
                    previous is not None and previous.text in ('|', 'for', 'catch')):
                return 'unknown'
            if parent not in scopes and self._in_let_pattern(index, scopes):
                return 'unknown'
        return None
    def _in_let_pattern(self, index, scopes):
        opening = self.parents[index]
        while opening is not None and self.parents[opening] not in scopes:
            opening = self.parents[opening]
        if opening is None:
            return False
        cursor = opening - 1
        while cursor >= 0 and self.parents[cursor] == self.parents[opening]:
            token = self.tokens[cursor]
            if token.text in ('=', ';', '=>') or self._line_between(token, self.tokens[cursor + 1]):
                break
            if token.text == 'let':
                return True
            cursor -= 1
        return False
    def _local_binding_kind(self, index, use):
        cursor = index + 1
        while cursor < use and self.parents[cursor] == self.parents[index]:
            if self.tokens[cursor].text in ('=', ';'):
                break
            if self.tokens[cursor].text in ('(', '['):
                cursor = self.pairs[cursor]
                if cursor >= use:
                    return None
            if self._line_between(self.tokens[cursor], self.tokens[cursor + 1]):
                return None
            cursor += 1
        if cursor >= use or self.tokens[cursor].text != '=' or cursor + 1 >= use:
            return None
        start = cursor + 1
        cursor = start
        while cursor < use:
            token = self.tokens[cursor]
            if token.text in DELIMITERS:
                cursor = self.pairs[cursor]
                if cursor >= use:
                    return None
                token = self.tokens[cursor]
            if token.text == ';':
                break
            following = self.tokens[cursor + 1]
            if self._starts_new_statement(token, following):
                cursor += 1
                break
            cursor += 1
        else:
            return None
        if self.tokens[index + 1].text == ':':
            return self._declared_binding_kind(index)
        value = self.tokens[start]
        if cursor == start + 1 and (value.kind == 'string' or
                value.kind == 'template' and value.text.startswith('f"')):
            return 'string'
        return None
    def _declared_binding_kind(self, index):
        start = index + 2
        if start + 1 >= len(self.tokens):
            return None
        first, second = self.tokens[start:start + 2]
        if first.text == 'String' and second.text in ('=', ',', ')'):
            return 'string'
        if first.text == '[' and second.text == ']':
            return 'slice'
        return None
    def _starts_new_statement(self, left, right):
        return (left.text not in ('as', 'catch', 'orelse', 'try', 'else')
                and self._operand_end(left) and self._line_between(left, right)
                and right.text not in ('.', '?.', '(', '[', 'as', '?',
                                       'catch', 'orelse', '??', 'else', '{'))
    def _fallbacks(self):
        reported_chains = set()
        for index, token in enumerate(self.tokens):
            if token.kind != 'ident' or token.text != 'orelse' or index in reported_chains:
                continue
            chain = self._orelse_chain(index)
            if len(chain) > 1:
                reported_chains.update(chain)
                self.note(issue_for('option_fallback', 'ambiguous', token,
                                    'unparenthesized `orelse` chain requires review to preserve left-associativity'))
                continue
            block = self.next_token(index)
            if block is not None and block.text == '{':
                close = self.pairs.get(index + 1)
                if close is None:
                    self.note(issue_for('option_fallback', 'ambiguous', token,
                                        '`orelse` fallback block is unbalanced'))
                    continue
                if self._fallback_exits(index + 1, close):
                    self._rewrite_fallback_guard(index)
                    continue
            self.edit(token.start, token.end, '??')
            self.note(issue_for('option_fallback', 'rewrite', token,
                                '`orelse` value fallback becomes `??`', '??'))
    def _orelse_chain(self, index):
        depth = self.depths[index]
        operators = [index]
        cursor = index + 1
        while cursor < len(self.tokens):
            token = self.tokens[cursor]
            if self.depths[cursor] < depth or (
                    self.depths[cursor] == depth and token.text in (',', ';', '}')):
                break
            if self.depths[cursor] == depth:
                if token.text in ('let', 'return', 'break', 'continue') or (
                        cursor > index + 1 and self._starts_new_statement(self.tokens[cursor - 1], token)):
                    break
                if token.text in ('orelse', 'catch', '??'):
                    operators.append(cursor)
            cursor += 1
        return operators
    def _fallback_exits(self, opening, close):
        for token in self.tokens[opening + 1:close]:
            if token.kind == 'ident' and token.text in ('return', 'break', 'continue'):
                return True
        return False
    def _rewrite_fallback_guard(self, index):
        let_index = self._statement_start(index)
        if let_index is None:
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` is not on a let statement'))
            return False
        eq_index = self._binding_equals(let_index, index)
        if eq_index is None:
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` has no binding'))
            return False
        if not self._same_initializer(eq_index, index):
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` is not in the let initializer'))
            return False
        close = self.pairs[index + 1]
        following = self.next_token(close)
        if (following is not None and following.text not in (';', '}')
                and not self._starts_new_statement(self.tokens[close], following)):
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` does not end the let initializer'))
            return False
        lhs = self.tokens[let_index + 1:eq_index]
        if not lhs:
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` needs a binding pattern'))
            return False
        binding = self._guard_pattern(lhs)
        if binding is None:
            self.note(issue_for('option_fallback', 'ambiguous', self.tokens[index],
                                'early-exit `orelse` needs a refutable `Some`/`Ok` binding'))
            return False
        pattern, typed_binding = binding
        let_token = self.tokens[let_index]
        equals = self.tokens[eq_index]
        prefix = self.source[let_token.start:lhs[0].start]
        before_equals = self.source[lhs[-1].end:equals.start] or ' '
        gap = self.source[equals.end:self.tokens[eq_index + 1].start]
        # Normalize ordinary horizontal whitespace after `=` to one space.
        # Preserve comments and multiline trivia verbatim.
        if gap and all(ch in ' \t' for ch in gap):
            gap = ' '
        self.edit(let_token.start, self.tokens[eq_index + 1].start,
                  prefix + pattern + before_equals + '=' + gap)
        self.edit(self.tokens[index].start, self.tokens[index].end, 'else')
        replacement = prefix + pattern + ' = ... else { ... }'
        if typed_binding:
            end = self.tokens[close]
            if following is not None and not self._line_between(end, following):
                separator = '; '
            else:
                separator = _line_break(self.source, end.end) + _line_indent(self.source, let_token.start)
            self.edit(end.end, end.end, separator + typed_binding)
            replacement += separator + typed_binding
        self.note(issue_for('option_fallback', 'rewrite', self.tokens[index],
                            'early-exit `orelse` becomes a let-else guard', replacement))
        return True
    def _same_initializer(self, start, stop):
        boundary = self.depths[start]
        cursor = start + 1
        while cursor < stop:
            if self._starts_new_statement(self.tokens[cursor - 1], self.tokens[cursor]):
                return False
            if self.tokens[cursor].text in ('(', '[', '{'):
                opening_close = self.pairs.get(cursor)
                if opening_close is None:
                    return False
                cursor = opening_close + 1
                continue
            if self.depths[cursor] < boundary:
                return False
            if self.tokens[cursor].text in (';', '=', 'let', 'return', 'break',
                                             'continue', '=>'):
                return False
            cursor += 1
        return True
    def _guard_pattern(self, lhs):
        first = lhs[0]
        mutable = first.text == 'mut' and first.kind == 'ident'
        if mutable:
            lhs = lhs[1:]
        if not lhs:
            return None
        text = self.source[lhs[0].start:lhs[-1].end]
        if (lhs[0].kind == 'ident' and
                (len(lhs) == 1 or (len(lhs) >= 3 and lhs[1].text == ':' and
                                   lhs[-1].kind in ('ident', 'number')))):
            annotation = ''
            if len(lhs) >= 3:
                annotation = self.source[lhs[0].end:lhs[-1].end]
            binding = self.source[first.start:lhs[0].end]
            if mutable and annotation:
                # The annotation belongs on a plain let after the guard.
                # Check the source text because template holes are opaque to lex().
                while True:
                    self.guard_payload_index += 1
                    payload = 'orelse_payload_{}'.format(self.guard_payload_index)
                    if payload not in self.source:
                        break
                return 'Some({})'.format(payload), 'let {}{} = {}'.format(binding, annotation, payload)
            if mutable and lhs[0].text == '_':
                gap = self.source[first.end:lhs[0].start]
                if gap and all(ch in ' \t' for ch in gap):
                    gap = ''
                binding = gap + self.source[lhs[0].start:lhs[0].end]
            return 'Some({}){}'.format(binding, annotation), ''
        if not mutable and lhs[0].kind == 'ident' and lhs[0].text in ('Some', 'Ok'):
            return text, ''
        return None
    def _statement_start(self, index):
        depth = self.depths[index]
        start = index - 1
        while start >= 0:
            token = self.tokens[start]
            if self.depths[start] < depth:
                return None
            if self.depths[start] == depth and token.text == ';':
                return None
            if self.depths[start] == depth and token.kind == 'ident' and token.text == 'let':
                previous = self.previous_token(start)
                return start if previous is None or previous.text not in ('if', 'while') else None
            start -= 1
        return None
    def _binding_equals(self, start, stop):
        depth = 0
        for index in range(start + 1, stop):
            token = self.tokens[index]
            if token.text in ('(', '[', '{'):
                depth += 1
            elif token.text in (')', ']', '}'):
                if depth == 0:
                    return None
                depth -= 1
            elif depth == 0 and token.text == '=':
                return index
            elif depth == 0 and token.text == ';':
                return None
        return None
    def _suffixes(self):
        for index, token in enumerate(self.tokens):
            if token.text != '?' or token.kind != 'symbol':
                continue
            previous = self.previous_token(index)
            if previous is None or not self._operand_end(previous):
                self.note(issue_for('propagation_suffix', 'ambiguous', token,
                                    'postfix `?` has no operand to propagate'))
                continue
            self.note(issue_for('propagation_suffix', 'residual', token,
                                'postfix `?` remains; replace with prefix `try` or a let-else guard'))
def migrate(source):
    return Migration(source).run()
def iter_keel_files(paths, exclusions=None):
    seen = set()
    excluded = []
    for raw in paths:
        path = Path(raw)
        if not path.exists():
            raise FileNotFoundError(str(path))
        candidates = [path] if path.is_file() else sorted(
            path.rglob('*.keel'), key=lambda item: str(item))
        for child in candidates:
            if child.suffix != '.keel':
                continue
            resolved = child.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            reason = excluded_path(child)
            if reason is not None:
                excluded.append((child, reason))
            else:
                yield child
    if exclusions is not None:
        exclusions.extend(excluded)
def process_file(path, excluded=None):
    if excluded is not None:
        return FileResult(path, '', '', excluded=excluded)
    try:
        source = path.read_bytes().decode('utf-8')
    except (OSError, UnicodeError) as exc:
        return FileResult(path, '', '',
                          error='{}: {}'.format(type(exc).__name__, exc))
    try:
        output, issues = migrate(source)
    except ReviewRequired as exc:
        return FileResult(path, source, source, error=str(exc))
    return FileResult(path, source, output, issues)
def atomic_write(path, text):
    path = Path(path)
    try:
        mode = path.stat().st_mode
    except OSError:
        mode = None
    fd, temporary = tempfile.mkstemp(prefix='.{}.'.format(path.name),
                                    suffix='.tmp', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(text.encode('utf-8')); stream.flush(); os.fsync(stream.fileno())
        if mode is not None: os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try: os.unlink(temporary)
        except OSError: pass
        raise
def run(mode, paths, report=False, check=False):
    exclusions = []
    try:
        files = list(iter_keel_files(paths, exclusions))
    except OSError as exc:
        print('error: {}'.format(exc), file=sys.stderr)
        return 2
    results = [process_file(path) for path in files]
    excluded_results = [process_file(path, reason) for path, reason in exclusions]
    errors = any(result.error is not None for result in results)
    # Preflight all inputs before writing so malformed files later in the
    # walk cannot leave earlier files partially migrated.
    if mode == 'apply' and not errors:
        for result in results:
            if not result.changed:
                continue
            try:
                atomic_write(result.path, result.output)
            except OSError as exc:
                result.error = '{}: {}'.format(type(exc).__name__, exc)
                errors = True
                break
    if report or mode == 'report':
        print(json.dumps({
            'version': VERSION,
            'files': [result.as_json() for result in results],
            'excluded': [{'path': str(result.path), 'reason': result.excluded}
                         for result in excluded_results],
        }, sort_keys=True, ensure_ascii=False))
    else:
        for result in results:
            if result.error is not None:
                print('{}: error: {}'.format(result.path, result.error),
                      file=sys.stderr)
                continue
            for issue in result.issues:
                print('{}:{}:{}: {} {}: {}'.format(
                    result.path, issue.line, issue.column, issue.status,
                    issue.rule, issue.reason))
    if errors:
        return 2
    if mode == 'apply':
        return 1 if any(result.unresolved for result in results) else 0
    if mode == 'check' or check:
        return 1 if any(result.changed or result.unresolved
                        for result in results) else 0
    return 0
def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Conservative v0.4.2 Keel syntax migration')
    parser.add_argument('--version', action='version', version=VERSION)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument('--check', action='store_true')
    mode_group.add_argument('--apply', action='store_true')
    parser.add_argument('--report', action='store_true')
    parser.add_argument('words', nargs='*', metavar='PATH')
    raw = list(sys.argv[1:] if argv is None else argv)
    # Accept the documented positional mode even when it appears before a
    # flag. argparse itself cannot alternate positional and option parsing.
    mode_word = None
    if raw and raw[0] in ('check', 'apply', 'report'): mode_word = raw.pop(0)
    args = parser.parse_args(raw)
    selected = 'check' if args.check else 'apply' if args.apply else None
    if (selected is not None and mode_word in ('check', 'apply')
            and selected != mode_word):
        parser.error('choose only one mode')
    if selected == 'apply' and (args.report or mode_word == 'report'):
        parser.error('--report cannot be combined with --apply')
    mode = {'report': 'report', 'check': 'check', 'apply': 'apply'}.get(mode_word, selected or ('report' if args.report else 'check'))
    report = args.report or mode == 'report'
    check = args.check or mode == 'check'
    return run(mode, args.words or ['.'], report=report, check=check)
if __name__ == '__main__':
    sys.exit(main())
