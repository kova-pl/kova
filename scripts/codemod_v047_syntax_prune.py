#!/usr/bin/env python3
"""Conservative v0.4.7 migration. No compiler or type information is required.

--check fails for edits and review items; --write applies only proven local
edits and fails while review items remain. --report-audit is read-only and
returns success unless input cannot be read/lexed. JSON contains each finding
and counts by rule and status; skipped files are included with their reason.
Semantic changes (ownership, lifetimes, scheduling, linking, and fallback
behavior) are review items, never guessed. String literals and locally typed
String receivers get .len() edits. Locally typed slices and arrays get review
findings in every mode. Audit mode also reports ambiguous receivers.
Template literals, including their interpolation holes, are kept opaque.
"""
import argparse
from bisect import bisect_right
from collections import Counter
import json
from pathlib import Path
import re
import sys

from migrate_v042_syntax import (IDENT, NUMBER, OPERATORS, TAGS, ReviewRequired,
                                 comment_end, quoted_end)

RULES = ('len_property', 'extern_c', 'string_type', 'pointer', 'ownership',
         'bind', 'header', 'tick', 'lazy_import', 'unwrap_or', 'with',
         'meta_fields', 'export_alias', 'annotation_equals')


def tokenize(source):
    """Lex source preserving offsets; fail closed on malformed protected text."""
    tokens, comments = [], []
    lines = [-1] + [m.start() for m in re.finditer('\n', source)]
    i = 0
    while i < len(source):
        c = source[i]
        if c.isspace():
            i += 1
            continue
        start = i
        if source.startswith('//', i):
            end = source.find('\n', i)
            i = len(source) if end < 0 else end
            comments.append(source[start:i])
            continue
        if source.startswith('/*', i):
            i = comment_end(source, i)
            continue
        # Rust-style raw strings are protected even if a frontend rejects them.
        raw = re.match(r'r(#+)"', source[i:]) if c == 'r' else None
        if raw:
            end_marker = '"' + raw.group(1)
            end = source.find(end_marker, i + raw.end())
            if end < 0:
                raise ReviewRequired('unterminated raw string')
            i, kind = end + len(end_marker), 'string'
        elif source.startswith('r"', i):
            end = source.find('"', i + 2)
            if end < 0:
                raise ReviewRequired('unterminated raw string')
            i, kind = end + 1, 'string'
        elif c in "\"'":
            i, kind = quoted_end(source, i), 'string' if c == '"' else 'char'
        else:
            ident = IDENT.match(source, i)
            number = NUMBER.match(source, i)
            if ident:
                i = ident.end()
                if ident.group() in TAGS and source[i:i+1] == '"':
                    i, kind = quoted_end(source, i, template=True), 'template'
                else:
                    kind = 'ident'
            elif number:
                i, kind = number.end(), 'number'
            else:
                op = next ( (op for op in OPERATORS if source.startswith(op, i)), c)
                if c not in '{}()[];,:.?+-*/%&|^!~=<>@' and op == c:
                    raise ReviewRequired('unexpected character at line %d' % bisect_right(lines, i))
                i, kind = i + len(op), 'symbol'
        tokens.append((source[start:i], start, i, bisect_right(lines, start), kind))
    return tokens, comments


def value_at(tokens, i):
    return tokens[i][0] if 0 <= i < len(tokens) else ''


def type_position(tokens, idx):
    """Recognize a type prefix after ':', '->', or a type declaration '='."""
    j = idx - 1
    depth = 0
    while j >= 0:
        t = tokens[j][0]
        if t == ']':
            depth += 1
        elif t == '[':
            if depth:
                depth -= 1
            elif j and tokens[j - 1][4] == 'ident':
                j -= 1
            else:
                return False
        elif depth:
            pass
        elif t in (',', '?', '*'):
            pass
        elif t == ':':
            # Distinguish declarations from call arguments and struct values.
            # The nearest unmatched delimiter identifies the owning construct.
            stack = []
            for k in range(j):
                item = tokens[k][0]
                if item in ('(', '[', '{'):
                    stack.append(k)
                elif item in (')', ']', '}') and stack:
                    stack.pop()
            opening = stack[-1] if stack else -1
            if value_at(tokens, opening) == '(':
                k = opening - 1
                while k >= 0 and tokens[k][0] not in (';', '{', '}', ')', '='):
                    if tokens[k][0] == 'fn':
                        return True
                    k -= 1
                return False
            # A let/const declaration may occur inside any block.
            k = j - 1
            while k > opening and tokens[k][0] not in (';', '=', '{', '}'):
                if tokens[k][0] in ('let', 'const'):
                    return True
                if tokens[k][3] < tokens[j][3]:
                    break
                k -= 1
            if value_at(tokens, opening) == '{':
                k = opening - 1
                while k >= 0 and tokens[k][0] not in (';', '{', '}', '='):
                    if tokens[k][0] == 'struct':
                        return True
                    k -= 1
            return False
        elif t == '->':
            return True
        elif t == '=':
            return j >= 2 and tokens[j-2][0] == 'type'
        elif tokens[j][4] == 'ident':
            if j and tokens[j-1][0] == '.':
                return False
        else:
            return False
        j -= 1
    return False


def analyze(source, *, audit_ambiguous_lengths=False):
    tokens, comments = tokenize(source)
    if any(re.search(r'//\s*codemod-ignore\b', c) for c in comments):
        return source, [], 'codemod-ignore'
    issues, edits = [], []
    # Assign signatures and bodies to their enclosing function. Declarations in
    # unrelated functions must not affect the classification of a receiver.
    scopes = [0] * len(tokens)
    pairs = {'(': ')', '[': ']', '{': '}'}
    for start, token in enumerate(tokens):
        if token[0] != 'fn':
            continue
        stack, body = [], False
        for end in range(start + 1, len(tokens)):
            item = tokens[end][0]
            if item == ';' and not stack:
                break
            if item == '{' and not stack:
                body = True
            if item in pairs:
                stack.append(pairs[item])
            elif stack and item == stack[-1]:
                stack.pop()
                if body and not stack:
                    for j in range(start, end + 1):
                        scopes[j] = start + 1
                    break

    # Repeated declarations of the same known kind are safe to classify. An
    # unknown binding or mixed kinds require review rather than a guessed edit.
    string_names = Counter()
    sequence_names = Counter()
    other_names = set()

    def uncertain_pattern(start, end):
        # Over-approximating pattern identifiers is deliberate: without type
        # information a constructor or field name can be a binding as well.
        for j in range(start, end):
            if tokens[j][4] == 'ident' and tokens[j][0] not in ('mut', 'ref', '_'):
                other_names.add((scopes[j], tokens[j][0]))

    def pattern_end(start, terminator):
        stack = []
        for j in range(start, len(tokens)):
            item = tokens[j][0]
            if not stack and item == terminator:
                return j
            if not stack and item in (';', '}'):
                break
            if item in pairs:
                stack.append(pairs[item])
            elif stack and item == stack[-1]:
                stack.pop()
        return -1

    for n, token in enumerate(tokens):
        if token[4] == 'ident' and n + 2 < len(tokens) and tokens[n+1][0] == ':':
            if scopes[n] == 0 and not (value_at(tokens, n-1) in ('let', 'const') or
                                       (value_at(tokens, n-1) == 'mut' and value_at(tokens, n-2) in ('let', 'const'))):
                continue
            name, spelling = (scopes[n], token[0]), tokens[n+2][0]
            if spelling in ('String', 'string', 'str', '[') and type_position(tokens, n+2):
                names = sequence_names if spelling == '[' else string_names
                names[name] += 1
            else:
                other_names.add(name)
        if token[0] in ('let', 'const'):
            k = n + 1
            if k < len(tokens) and tokens[k][0] == 'mut':
                k += 1
            if k < len(tokens) and tokens[k][4] == 'ident' and (k + 1 >= len(tokens) or tokens[k+1][0] != ':'):
                other_names.add((scopes[k], tokens[k][0]))
            if scopes[n] and k < len(tokens) and (value_at(tokens, k) in ('(', '[', '{') or (
                    tokens[k][4] == 'ident' and value_at(tokens, k+1) in ('(', '{'))):
                end = pattern_end(k, '=')
                if end >= 0:
                    uncertain_pattern(k, end)
        if scopes[n] and token[0] == 'for':
            end = pattern_end(n + 1, 'in')
            if end >= 0:
                uncertain_pattern(n + 1, end)
        if (scopes[n] and token[0] == 'catch' and n + 2 < len(tokens)
                and tokens[n+1][4] == 'ident' and value_at(tokens, n+2) == '{'):
            uncertain_pattern(n + 1, n + 2)
        if scopes[n] and token[0] == '|':
            # A closure or catch parameter list contains only pattern tokens.
            end = n + 1
            while end < len(tokens) and value_at(tokens, end) not in ('|', ';', '{', '}', '=', '=>'):
                end += 1
            if value_at(tokens, end) == '|':
                uncertain_pattern(n + 1, end)
        if scopes[n] and token[0] == '=>':
            # Scan backwards across nested constructor/tuple patterns to the
            # start of the arm. Names from guards also conservatively block.
            stack = []
            j = n - 1
            reverse_pairs = {')': '(', ']': '[', '}': '{'}
            while j >= 0 and scopes[j] == scopes[n]:
                item = value_at(tokens, j)
                if not stack and item in ('{', '}', ',', ';', '=>'):
                    break
                if item in reverse_pairs:
                    stack.append(reverse_pairs[item])
                elif stack and item == stack[-1]:
                    stack.pop()
                j -= 1
            uncertain_pattern(j + 1, n)
    def value(i):
        return tokens[i][0] if 0 <= i < len(tokens) else ''
    def add(rule, i, replacement=None, reason='requires semantic review'):
        text, start, end, line, _ = tokens[i]
        status = 'edit' if replacement is not None else 'review'
        issues.append(dict(rule=rule, status=status, line=line, text=text,
                           reason=reason, **({'replacement': replacement} if replacement is not None else {})))
        if replacement is not None:
            edits.append((start, end, replacement))
    def pair_end(i, close):
        stack = [close]
        pairs = {'(': ')', '[': ']', '{': '}'}
        for j in range(i + 1, len(tokens)):
            t = value(j)
            if t in pairs:
                stack.append(pairs[t])
            elif t == stack[-1]:
                stack.pop()
                if not stack:
                    return j
        return -1
    for i, tok in enumerate(tokens):
        t = tok[0]
        prev, nxt = value(i-1), value(i+1)
        if t == 'len' and prev == '.' and nxt not in ('(', ':', '=', '+=', '-=', '*=', '/='):
            receiver = value(i-2)
            name = (scopes[i], receiver)
            module_name = (0, receiver)
            module_known = string_names[module_name] or sequence_names[module_name]
            shadowed = name in other_names and module_known
            if not (string_names[name] or sequence_names[name] or name in other_names):
                name = module_name
            simple = value(i-3) not in ('.', '::')
            known_string = string_names[name]
            known_sequence = sequence_names[name]
            if i >= 2 and tokens[i-2][4] == 'string':
                add('len_property', i, 'len()', 'String literal length property')
            elif simple and known_string and not known_sequence and name not in other_names:
                add('len_property', i, 'len()', 'locally declared String property')
            elif simple and known_sequence and not known_string and name not in other_names:
                add('len_property', i, reason='locally declared slice or array length; use .len()')
            elif simple and (known_string or known_sequence or shadowed):
                add('len_property', i, reason='receiver has ambiguous declarations; review length property')
            elif audit_ambiguous_lengths:
                add('len_property', i, reason='receiver type may have a field named len')
        elif t == '"c"' and prev == 'extern':
            add('extern_c', i, '"C"', 'canonical C ABI spelling')
        elif t in ('string', 'str') and prev not in ('.', '::') and nxt not in ('.', '::', ':') and type_position(tokens, i):
            add('string_type', i, 'String', 'legacy type spelling')
        elif t == '*' and nxt not in ('mut', 'const') and type_position(tokens, i):
            add('pointer', i, '*const ', 'make the default raw pointer qualifier explicit')
        elif t == 'own' and nxt and (tokens[i+1][4] == 'ident' or nxt in ('*', '[', '(')) and type_position(tokens, i):
            add('ownership', i)
        elif t == 'bind' and nxt == '[' and prev not in ('.', 'fn'):
            add('bind', i)
        elif t == 'hdr' and prev == '[' and nxt == ':':
            add('header', i)
        elif t == 'tick' and nxt == '(' and prev not in ('.', 'fn'):
            end = pair_end(i + 1, ')')
            if end >= 0 and value(end + 1) == '=>':
                add('tick', i, reason='convert select duration to nanoseconds, preserving saturation')
        elif t == 'lazy' and nxt == 'import':
            add('lazy_import', i)
        elif t == 'unwrap_or' and prev == '.' and nxt == '(':
            add('unwrap_or', i)
        elif t == 'with' and nxt == '(' and prev not in ('.', 'fn'):
            end = pair_end(i + 1, ')')
            has_colon = False
            depth = 0
            for j in range(i + 2, end if end >= 0 else i + 2):
                tok = value(j)
                if tok in ('(', '[', '{'):
                    depth += 1
                elif tok in (')', ']', '}'):
                    depth -= 1
                elif depth == 0 and tok == ':':
                    has_colon = True
                    break
            if not has_colon:
                add('with', i, reason='manager kind requires type information')
        elif ((t == 'fields' and prev == '.' and value(i-2) == 'meta' and nxt == '[')
              or (t == 'fields_of' and prev != 'fn' and
                  (nxt == '[' or (nxt == '(' and value(i+2) == 'comptime')))):
            add('meta_fields', i)
        elif t == 'export' and prev == '@' and nxt == '(' and any(
                value(j) in ('name', 'symbol') and value(j + 1) in (':', '=')
                for j in range(i + 2, pair_end(i + 1, ')'))):
            add('export_alias', i, reason='export name and ABI are externally observable')
        elif t == '=' and i >= 3 and tokens[i-1][4] == 'ident':
            # An equals sign in an annotation argument list only, at top level.
            j = i - 2
            while j >= 0 and value(j) not in ('(', ')', '{', '}', ';'):
                j -= 1
            if value(j) == '(' and j >= 2 and value(j-2) == '@':
                add('annotation_equals', i, ':', 'canonical named annotation argument')
    out = source
    for start, end, replacement in reversed(edits):
        out = out[:start] + replacement + out[end:]
    return out, issues, None


def paths_for(roots):
    paths = set()
    for root in roots:
        p = Path(root)
        if not p.exists():
            raise OSError('path does not exist: ' + str(p))
        if p.is_file():
            if p.suffix == '.kova':
                paths.add(p)
        else:
            paths.update(q for q in p.rglob('*.kova') if q.is_file())
    return sorted(paths, key=lambda p: str(p))


def is_negative_fixture(path):
    def negative_name(name):
        return (name in {"neg", "negative", "compile_fail"}
                or name.startswith(("neg_", "negative_"))
                or "_neg_" in name or "_fail_" in name
                or name.endswith(("_neg", "_negative", "_fail")))

    return negative_name(path.stem.lower()) or any(negative_name(part.lower()) for part in path.parent.parts)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check', action='store_true')
    modes.add_argument('--write', action='store_true')
    modes.add_argument('--report-audit', action='store_true')
    parser.add_argument('--paths', nargs='+', default=['compiler', 'std', 'runtime', 'tests'])
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    results, pending = [], []
    counts = {rule: {'edit': 0, 'review': 0} for rule in RULES}
    errors = False
    try:
        paths = paths_for(args.paths)
        for path in paths:
            record = {'path': str(path), 'issues': []}
            if is_negative_fixture(path):
                record['skipped'] = 'negative diagnostic filename'
            else:
                try:
                    with path.open('r', encoding='utf-8', newline='') as f:
                        source = f.read()
                    output, issues, skipped = analyze(
                        source, audit_ambiguous_lengths=args.report_audit)
                    record['issues'] = issues
                    if skipped:
                        record['skipped'] = skipped
                    for issue in issues:
                        counts[issue['rule']][issue['status']] += 1
                    if output != source:
                        pending.append((path, output))
                except (OSError, UnicodeError, ReviewRequired) as exc:
                    record['error'] = str(exc)
                    errors = True
            results.append(record)
        if args.write and not errors:
            for path, output in pending:
                with path.open('w', encoding='utf-8', newline='') as f:
                    f.write(output)
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    summary = {'counts': counts, 'files': results, 'errors': errors}
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        for rec in results:
            if 'error' in rec:
                print(f"{rec['path']}: error: {rec['error']}")
            for issue in rec['issues']:
                print(f"{rec['path']}:{issue['line']}: {issue['rule']} [{issue['status']}]: {issue['reason']}")
        for rule, count in counts.items():
            print(f"{rule}: edit={count['edit']} review={count['review']}")
    if errors:
        return 2
    if args.check and any(sum(c.values()) for c in counts.values()):
        return 1
    if args.write and any(c['review'] for c in counts.values()):
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
