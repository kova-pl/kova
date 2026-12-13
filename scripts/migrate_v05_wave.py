#!/usr/bin/env python3
"""Conservative, deterministic v0.5 syntax migration.

Directories are traversed in sorted order. The default is a read-only report;
--check fails when edits are available, --write applies them, and --diff shows
unified diffs. Diagnostics that cannot be resolved safely are reported.
"""
import argparse
import difflib
import json
import os
from pathlib import Path
import re
import sys

from migrate_v042_syntax import (IDENT, NUMBER, OPERATORS, SINGLE, TAGS,
    Token, ReviewRequired, comment_end, quoted_end, pairs, atomic_write)

CONTAINERS = frozenset('Vec Bytes Buf Deque HashMap HashSet BTreeMap BTreeSet String RingBuf BitSet Arena Slab'.split())
RULES = ('arrays', 'try', 'constructors', 'bytes')


def lex(source):
    """Lex with opaque literals, including raw and interpolated strings."""
    tokens = []
    i = 0
    while i < len(source):
        if source[i].isspace():
            i += 1
            continue
        if source.startswith('//', i):
            end = source.find('\n', i)
            i = len(source) if end < 0 else end
            continue
        if source.startswith('/*', i):
            i = comment_end(source, i)
            continue
        start = i
        raw = re.match(r'(?:br|rb|r)(#*)"', source[i:])
        ident = IDENT.match(source, i)
        if raw:
            terminator = '"' + raw.group(1)
            end = source.find(terminator, i + raw.end())
            if end < 0:
                raise ReviewRequired('unterminated raw string')
            i = end + len(terminator)
            kind = 'string'
        elif source[i] in "\"'":
            i = quoted_end(source, i)
            kind = 'string'
        elif ident and ident.end() < len(source) and source[ident.end()] == '"' and ident.group() in TAGS | {'fr', 'rf'}:
            i = quoted_end(source, ident.end(), template=True)
            kind = 'string'
        elif ident:
            i = ident.end()
            kind = 'ident'
        else:
            number = NUMBER.match(source, i)
            if number:
                i = number.end()
                # Numeric suffixes are part of the same literal.
                suffix = IDENT.match(source, i)
                if suffix:
                    i = suffix.end()
                kind = 'number'
            else:
                op = next((op for op in OPERATORS if source.startswith(op, i)), None)
                if op:
                    i += len(op)
                elif source[i] in SINGLE:
                    i += 1
                else:
                    raise ReviewRequired('unexpected character at offset {}'.format(i))
                kind = 'symbol'
        line = source.count('\n', 0, start) + 1
        col = start - source.rfind('\n', 0, start)
        tokens.append(Token(source[start:i], start, i, line, col, kind))
    return tokens


def replace(source, edits):
    for start, end, text in sorted(edits, reverse=True):
        source = source[:start] + text + source[end:]
    return source


def declaration_keyword(tokens, opening, match):
    # Skip the complete generic list, including nested type arguments.
    k = opening - 1
    if k >= 0 and tokens[k].text == ']':
        k = match[k] - 1
    if k > 0 and tokens[k].kind == 'ident':
        while k >= 2 and tokens[k-1].text == '.' and tokens[k-2].kind == 'ident':
            k -= 2
        if k == 0:
            return None
        return tokens[k-1].text
    return None


def in_type_context(tokens, idx, match):
    """Recognize syntactic type introducers and nested type argument lists."""
    j = idx - 1
    while j >= 0:
        if j and tokens[j].text in ('const', 'mut') and tokens[j-1].text == '*':
            j -= 2
        elif tokens[j].text == 'mut' and j and tokens[j-1].text == ']':
            j -= 1
        elif tokens[j].text == ']' and match[j] == j - 1:
            j -= 2
        else:
            break
    if j < 0:
        return False
    prev = tokens[j].text
    if prev in ('->', 'as'):
        return True
    if prev == ':':
        # Only the immediate declaration head may introduce this annotation.
        k = j - 2
        if k >= 0 and tokens[k].text == 'mut':
            k -= 1
        if k >= 0 and tokens[k].text in ('let', 'const', 'static'):
            return True
        k = j - 1
        while k >= 0:
            if tokens[k].text in (']', ')', '}'):
                k = match[k]
            elif tokens[k].text in ('(', '{', '['):
                keyword = {'(': ('fn',), '{': ('struct', 'enum', 'trait', 'impl'), '[': ()}[tokens[k].text]
                return declaration_keyword(tokens, k, match) in keyword
            k -= 1
        return False
    if prev == '=':
        k = j - 1
        while k >= 0 and tokens[k].text not in (';', '{', '}') and tokens[k].line == tokens[j].line:
            if tokens[k].text == 'type':
                return True
            k -= 1
    # Nested arrays and generic arguments: require an enclosing type context,
    # or an unmistakable capitalized type name for generic arguments.
    stack = []
    for k in range(idx):
        t = tokens[k].text
        if t in ('[', '(', '{'):
            stack.append(k)
        elif t in (']', ')', '}') and stack:
            stack.pop()
    if stack:
        opening = stack[-1]
        if tokens[opening].text == '[':
            if opening > 0 and tokens[opening - 1].kind == 'ident':
                name = tokens[opening - 1].text
                return name[:1].isupper() or in_type_context(tokens, opening - 1, match)
            return in_type_context(tokens, opening, match)
        if tokens[opening].text == '(' and opening > 0:
            if prev in ('(', ',') and in_type_context(tokens, opening, match):
                return True
            # Enum variant tuple payloads are type-only.
            for b in reversed(stack[:-1]):
                if tokens[b].text == '{':
                    return declaration_keyword(tokens, b, match) == 'enum'
    return False


def arrays(source):
    # Innermost first, re-lexing after each edit keeps nested offsets correct.
    while True:
        ts = lex(source)
        match = pairs(ts)
        edit = None
        for i in reversed(range(len(ts))):
            if ts[i].text != '[':
                continue
            end = match[i]
            j = i + 1
            semi = None
            while j < end:
                if ts[j].text in ('[', '(', '{'):
                    j = match[j] + 1
                elif ts[j].text == ';':
                    semi = j
                    break
                else:
                    j += 1
            if semi is None or semi == i + 1 or semi + 1 == end or not in_type_context(ts, i, match):
                continue
            # Preserve the original trivia attached to each side of the semicolon.
            elem = source[ts[i].end:ts[semi].start]
            length = source[ts[semi].end:ts[end].start]
            if '//' in elem or '//' in length or '/*' in elem or '/*' in length:
                continue  # Moving comments across a delimiter is ambiguous.
            edit = (ts[i].start, ts[end].end, '[' + length.strip() + ']' + elem.strip())
            break
        if not edit:
            return source
        source = replace(source, [edit])


def expression_end(ts, match, start):
    """Consume one unary operand and its postfix chain, never the next body."""
    j = start
    while j < len(ts) and ts[j].text in ('!', '-', '~', '*', '&', 'move', 'new'):
        j += 1
    wrap = j != start
    if j >= len(ts) or ts[j].text in ('try', 'if', 'match', 'while'):
        return start, False
    if ts[j].text == 'unsafe' and j + 1 < len(ts) and ts[j+1].text == '{':
        j = match[j+1] + 1
    elif ts[j].text in ('(', '[', '{'):
        j = match[j] + 1
    elif ts[j].kind != 'symbol':
        j += 1
    else:
        return start, False
    while j < len(ts):
        t = ts[j].text
        if t in ('(', '['):
            j = match[j] + 1
        elif t == '{' and (ts[j-1].kind == 'ident' or ts[j-1].text == ']'):
            # Only a following postfix disambiguates a literal from a body.
            after = match[j] + 1
            if after >= len(ts) or ts[after].text not in ('.', '?.', '?', '[', '('):
                return start, False
            k = start - 2
            while k >= 0 and ts[k].text not in ('(', '[', '{', ';', '}'):
                if ts[k].text in ('if', 'while', 'match'):
                    return start, False
                if ts[k].text in (')', ']'):
                    k = match[k]
                k -= 1
            j = after
        elif t in ('.', '?.', '::', 'as') and j + 1 < len(ts):
            wrap |= t == 'as'
            j += 2
        elif t == '?':
            j += 1
        else:
            break
    # Two adjacent question marks lex as the fallback operator.
    return j, wrap or ts[j-1].text == '?'


def tries(source):
    # Rewrite innermost first. The prefix is removed without altering its operand.
    while True:
        ts = lex(source)
        match = pairs(ts)
        edits = []
        for i in reversed(range(len(ts))):
            if ts[i].text != 'try' or i + 1 >= len(ts) or (i and ts[i-1].text in ('.', '?.')):
                continue
            end, complex_expr = expression_end(ts, match, i + 1)
            if end == i + 1 or (edits and ts[end-1].end > edits[-1][0]):
                continue
            operand = source[ts[i].end:ts[end-1].end]
            # Preserve comments after try while removing whitespace only.
            stripped = operand.lstrip()
            if stripped.startswith(('//', '/*')):
                continue
            replacement = '(' + stripped + ')?' if complex_expr else stripped + '?'
            edits.append((ts[i].start, ts[end-1].end, replacement))
        if not edits:
            return source
        source = replace(source, edits)


def bytes_context(ts, match, start, after):
    """Use only evidence about the call itself, not another call on its line."""
    while start and ts[start-1].text == '(' and match[start-1] == after:
        if start >= 2:
            callee = ts[start-2]
            if callee.text in (']', ')') or (callee.kind == 'ident' and callee.text not in ('return', 'try')):
                break  # Argument of another call.
        start -= 1
        after += 1
    prev = ts[start-1].text if start else ''
    if prev == 'try' or (after < len(ts) and ts[after].text in ('?', '??', 'catch')):
        return 'fallible', 'propagated or caught'

    def annotation(begin, end):
        if begin < end and ts[begin].text == 'Result' and begin + 1 < end and ts[begin+1].text == '[' and match[begin+1] == end - 1:
            return 'fallible', 'explicit Result type'
        if begin + 1 == end and ts[begin].text == 'Bytes':
            return 'infallible', 'explicit Bytes type'
        return 'ambiguous', 'unknown expected type'

    if prev == '=':
        k = start - 2
        if k >= 0 and ts[k].text == ']':
            k = match[k] - 1
        if k > 0 and ts[k-1].text == ':':
            return annotation(k, start - 1)
    if prev == 'return' or (prev == '{' and after < len(ts) and ts[after].text == '}'):
        # Walk out through nested blocks, skipping completed delimiter pairs.
        k = start - 1
        while k >= 0:
            if ts[k].text in (']', ')', '}'):
                k = match[k]
            elif ts[k].text == '{':
                typ = k - 1
                if typ >= 0 and ts[typ].text == ']':
                    typ = match[typ] - 1
                if typ > 0 and ts[typ-1].text == '->':
                    return annotation(typ, k)
                if k and ts[k-1].text == ')':
                    params = match[k-1]
                    if any(t.text == 'fn' for t in ts[max(0, params-5):params]):
                        break
            k -= 1
    return 'ambiguous', 'no explicit result context'


def constructors_and_bytes(source, enabled, extra):
    ts = lex(source)
    match = pairs(ts)
    edits, reports = [], []
    for i in range(len(ts) - 3):
        a, dot, method, opening = ts[i:i+4]
        if dot.text != '.' or opening.text != '(' or a.kind != 'ident':
            continue
        # A qualified variable or expression is not an allowlisted type receiver.
        if i and ts[i-1].text in ('.', '?.', '::'):
            continue
        if 'constructors' in enabled and a.text in CONTAINERS | extra and method.text == 'create':
            edits.append((method.start, method.end, 'new'))
        if a.text != 'Bytes' or method.text != 'owned_with_capacity':
            continue
        end = match[i+3]
        classification, reason = bytes_context(ts, match, i, end + 1)
        reports.append(dict(rule='bytes', line=a.line, column=a.column, classification=classification, reason=reason))
        if classification == 'fallible' and 'bytes' in enabled:
            edits.append((method.start, method.end, 'try_with_capacity'))
    return replace(source, edits), reports


def parse_diagnostics(path):
    if not path:
        return []
    text = Path(path).read_text(encoding='utf-8')
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        try:
            data = [json.loads(line) for line in text.splitlines() if line.strip()]
        except json.JSONDecodeError:
            data = None
    records = []
    def visit(obj, inherited=None):
        if isinstance(obj, list):
            for item in obj:
                visit(item, inherited)
        elif isinstance(obj, dict):
            file = obj.get('file', inherited)
            msg = obj.get('message', obj.get('msg', ''))
            loc = obj.get('loc', '')
            if isinstance(loc, str):
                m = re.match(r'^(.*):(\d+):(\d+)$', loc)
                if m:
                    file, line, col = m.group(1), int(m.group(2)), int(m.group(3))
                else:
                    line, col = obj.get('line'), obj.get('col', obj.get('column'))
            else:
                line, col = obj.get('line'), obj.get('col', obj.get('column'))
            if isinstance(msg, str) and re.search(r'immutable', msg, re.I) and re.search(r'assign|mutat', msg, re.I):
                name = re.search(r'(?:let mut\s+|(?:variable or field|binding|variable)\s+)[`\'"]?([A-Za-z_]\w*)', msg)
                records.append((file, line, col, name.group(1) if name else None))
            for key, value in obj.items():
                if isinstance(value, (dict, list)):
                    visit(value, file)
    if data is not None:
        visit(data)
    else:
        for line in text.splitlines():
            m = re.match(r'^(.*?):(\d+):(\d+):\s*(.*)$', line)
            if m:
                visit(dict(file=m.group(1), line=int(m.group(2)), col=int(m.group(3)), message=m.group(4)))
    return records


def next_boundary(ts, matching, start, stops):
    """Scan a single delimiter level, skipping balanced subexpressions."""
    j = start
    while j < len(ts) and ts[j].text not in stops:
        if ts[j].text in (')', ']', '}'):
            break
        j = matching[j] + 1 if ts[j].text in ('(', '[', '{') else j + 1
    return j


def pattern_shadow(ts, matching, target, name):
    """Return the innermost unsupported binding active at the diagnostic."""
    shadow = -1
    for i in range(target):
        word = ts[i].text
        if word == '=>':
            begin = i - 1
            while begin >= 0 and ts[begin].text not in ('{', ',', ';', '=>'):
                if ts[begin].text in (')', ']', '}'):
                    begin = matching[begin]
                begin -= 1
            if (any(t.text == name for t in ts[begin+1:i]) and
                    target < next_boundary(ts, matching, i+1, {','})):
                shadow = i
        elif word == 'for' or (word == 'let' and i and ts[i-1].text in ('if', 'while')):
            separator = 'in' if word == 'for' else '='
            end = next_boundary(ts, matching, i+1, {separator, ';'})
            if end >= target or ts[end].text != separator or not any(t.text == name for t in ts[i+1:end]):
                continue
            body = next_boundary(ts, matching, end+1, {'{', ';'})
            if body < target and ts[body].text == '{' and target < matching[body]:
                shadow = body
    return shadow


def apply_diagnostics(source, path, records):
    ts = lex(source)
    matching = pairs(ts)
    reports, edits = [], set()
    for file, line, col, name in records:
        if not file or Path(file).resolve() != path.resolve():
            continue
        try:
            line, col = int(line), int(col)
        except (ValueError, TypeError):
            reports.append(dict(rule='mut', status='ambiguous', reason='missing diagnostic location'))
            continue
        target = next((i for i, t in enumerate(ts) if (t.line, t.column) >= (line, col)), len(ts))
        shadow = pattern_shadow(ts, matching, target, name) if name else -1
        candidates = []
        stack = []
        parameter_scopes = set()
        target_stack = None
        for i, token in enumerate(ts):
            if (token.line, token.column) > (line, col) and target_stack is None:
                target_stack = tuple(stack)
            if token.text == '{':
                # A nested function parameter may shadow an outer let. Do not
                # silently make that unrelated outer binding mutable.
                if name and i and ts[i-1].text == ')':
                    opening = matching[i-1]
                    params = ts[opening+1:i-1]
                    if (declaration_keyword(ts, opening, matching) == 'fn' and
                            any(t.text == name and k+1 < len(params) and
                                params[k+1].text == ':' for k, t in enumerate(params))):
                        parameter_scopes.add(i)
                stack.append(i)
            elif token.text == '}':
                if stack:
                    stack.pop()
            elif token.text == 'let' and i + 1 < len(ts):
                if i and ts[i-1].text in ('if', 'while'):
                    continue
                binding = ts[i+1]
                mutable = binding.text == 'mut' and i + 2 < len(ts)
                if mutable and i + 2 < len(ts):
                    binding = ts[i+2]
                first = i + 2 if mutable else i + 1
                if ts[first].text == '(' or (first + 1 < len(ts) and ts[first+1].text in ('(', '{')):
                    opening = first if ts[first].text == '(' else first + 1
                    if (matching[opening] < target and any(t.text == name for t in ts[opening+1:matching[opening]])
                            and all(target < matching[b] for b in stack)):
                        shadow = max(shadow, i)
                    continue
                if binding.kind != 'ident' or (name and binding.text != name):
                    continue
                if (binding.line, binding.column) <= (line, col) or (token.line, token.column) == (line, col):
                    candidates.append((tuple(stack), token, binding, mutable))
        if target_stack is None:
            target_stack = tuple(stack)
        candidates = [c for c in candidates if target_stack[:len(c[0])] == c[0]]
        # Without a reported name, only an exact declaration location is safe.
        if not name:
            candidates = [c for c in candidates if c[1].line == line and c[1].column == col or c[2].line == line and c[2].column == col]
        if candidates:
            scope, token, binding, mutable = max(candidates, key=lambda c: (len(c[0]), c[1].start))
            if shadow >= 0 and token.start < ts[shadow].start:
                reports.append(dict(rule='mut', line=line, column=col, status='ambiguous', reason='loop or pattern binding shadows the declaration'))
            elif any(scope_id in parameter_scopes for scope_id in target_stack[len(scope):]):
                reports.append(dict(rule='mut', line=line, column=col, status='ambiguous', reason='a function parameter shadows the binding'))
            elif not mutable:
                edits.add((token.end, token.end, ' mut'))
        else:
            reports.append(dict(rule='mut', line=line, column=col, status='ambiguous', reason='binding declaration not resolved'))
    return replace(source, edits), reports


def migrate(source, path, enabled, extra, diagnostics):
    # Diagnostics use original coordinates, so they must run first.
    output, reports = apply_diagnostics(source, path, diagnostics)
    output, classified = constructors_and_bytes(output, enabled, extra)
    reports.extend(classified)
    if 'arrays' in enabled:
        output = arrays(output)
    if 'try' in enabled:
        output = tries(output)
    return output, reports


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--write', action='store_true')
    p.add_argument('--diff', action='store_true')
    p.add_argument('--json', action='store_true')
    p.add_argument('--audit-bytes', action='store_true', help='include Bytes classifications (also reported by default)')
    p.add_argument('--from-diag', metavar='PATH')
    p.add_argument('--only', action='append', choices=RULES, help='enable only the selected rule; repeat to combine')
    p.add_argument('--constructor', action='append', default=[], help='additional retired type name')
    p.add_argument('paths', nargs='*', default=['.'])
    args = p.parse_args(argv)
    try:
        diagnostics = parse_diagnostics(args.from_diag)
        paths = set()
        for name in args.paths:
            path = Path(name)
            if path.is_dir():
                paths.update(p for p in path.rglob('*.kova') if p.is_file())
            elif path.is_file():
                paths.add(path)
            else:
                raise OSError('path does not exist: ' + name)
        results = []
        for path in sorted(paths, key=str):
            with path.open(encoding='utf-8', newline='') as f:
                source = f.read()
            output, issues = migrate(source, path, set(args.only or RULES), set(args.constructor), diagnostics)
            results.append((path, source, output, issues))
        if args.write:
            for path, source, output, _ in results:
                if source != output:
                    atomic_write(path, output)
        if args.json:
            print(json.dumps({'files': [dict(path=str(path), changed=source != output, issues=issues) for path, source, output, issues in results]}, indent=2))
        else:
            for path, source, output, issues in results:
                if source != output:
                    print('{}: changes needed'.format(path), file=sys.stderr if args.diff else sys.stdout)
                for issue in issues:
                    print('{}:{}:{}: {}: {}'.format(path, issue.get('line', 0), issue.get('column', 0), issue['rule'], issue.get('classification', issue.get('status', '') + ': ' + issue.get('reason', ''))), file=sys.stderr if args.diff else sys.stdout)
                if args.diff:
                    sys.stdout.writelines(difflib.unified_diff(source.splitlines(keepends=True), output.splitlines(keepends=True), fromfile=str(path), tofile=str(path)))
        return 1 if args.check and any(a != b for _, a, b, _ in results) else 0
    except (OSError, UnicodeError, ReviewRequired, ValueError) as exc:
        print('migrate_v05_wave: {}'.format(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
