#!/usr/bin/env python3
"""Conservative BC-04 compatibility-cast migration (no compiler dependency).

Usage: migrate_bc04_as.py {check,apply,report} [FILE_OR_DIRECTORY ...]
The equivalent --check/--apply/--report spellings are accepted. Default: check
compiler/state*.keel. report emits JSON and never writes; check exits 1 if casts
remain; apply exits 1 if ambiguous casts remain. Errors exit 2. --pointer-width
32|64 is required when a numeric decision depends on usize/isize's width.

Only explicit local/parameter types, default numeric literals, homogeneous
primitive expressions and earlier casts establish types. Calls, fields, aliases,
pattern/closure bindings and generic scopes require manual review. Rewrites use
qualified builtins, retain trivia and evaluate the original operand once. This
is intentionally a recognizer, not a replacement for Keel's type checker.
"""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys


ROOT = Path(__file__).resolve().parents[1]
NUMERIC = {f'{sign}{width}' for sign in 'iu' for width in (8, 16, 32, 64, 128)} | {
    'usize', 'isize', 'f32', 'f64',
}
IDENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
NUMBER = re.compile(r'(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|'
                    r'[0-9][0-9_]*(?:\.[0-9][0-9_]*)?(?:[eE][+-]?[0-9_]+)?)')
OPERATORS = re.compile(r'<<=|>>=|->|=>|::|<<|>>|==|!=|<=|>=|&&|\|\||\+\+|[-+*/%&|^]=|\.\.')
BINARY = {'|': 1, '^': 2, '&': 3, '<<': 4, '>>': 4,
          '+': 5, '-': 5, '*': 6, '/': 6, '%': 6}
RESERVED = {'return', 'if', 'while', 'for', 'match', 'unsafe', 'let', 'mut', 'fn',
            'else', 'defer', 'move', 'try', 'new', 'as', 'in'}


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    kind: str = 'symbol'


class ReviewRequired(ValueError):
    pass


def quoted_end(source, start, template=False):
    quote = source[start]
    i = start + 1
    while i < len(source):
        if source[i] == '\\':
            i += 2
        elif source[i] == quote:
            return i + 1
        elif template and source[i:i + 2] in ('{{', '}}'):
            i += 2
        elif template and source[i] == '{':
            depth = 1
            i += 1
            while i < len(source) and depth:
                if source.startswith('//', i):
                    end = source.find('\n', i)
                    i = len(source) if end < 0 else end
                elif source[i] in '\"\'':
                    prefix = re.search(r'(?:^|[^A-Za-z_0-9])(f|sql|cmd|log)$', source[start:i])
                    i = quoted_end(source, i, template=bool(prefix))
                else:
                    depth += (source[i] == '{') - (source[i] == '}')
                    i += 1
            if depth:
                raise ReviewRequired('unterminated template interpolation')
        else:
            i += 1
    raise ReviewRequired('unterminated quoted literal')


def lex(source):
    """Keep offsets into the original text; never normalize its trivia."""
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
            depth = 1
            i += 2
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
            continue
        start = i
        tag = re.match(r'(?:f|sql|cmd|log)"', source[i:])
        if tag:
            i = quoted_end(source, i + len(tag.group()) - 1, template=True)
            tokens.append(Token(source[start:i], start, i, 'template'))
            continue
        if source[i] in '\"\'':
            i = quoted_end(source, i)
            tokens.append(Token(source[start:i], start, i, 'quoted'))
            continue
        match = IDENT.match(source, i) or NUMBER.match(source, i) or OPERATORS.match(source, i)
        i = match.end() if match else i + 1
        kind = 'number' if source[start].isdigit() else 'symbol'
        tokens.append(Token(source[start:i], start, i, kind))
    return tokens


def delimiters(tokens):
    pairs, stack = {}, []
    for i, token in enumerate(tokens):
        if token.text in ('(', '[', '{'):
            stack.append(i)
        elif token.text in (')', ']', '}'):
            if not stack or tokens[stack[-1]].text != {')': '(', ']': '[', '}': '{'}[token.text]:
                raise ReviewRequired('unbalanced delimiters')
            opening = stack.pop()
            pairs[opening] = i
            pairs[i] = opening
    if stack:
        raise ReviewRequired('unbalanced delimiters')
    return pairs


class Migration:
    def __init__(self, source, pointer_width=None):
        self.source = source
        self.pointer_width = pointer_width
        self.tokens = lex(source)
        self.words = [token.text for token in self.tokens]
        self.pairs = delimiters(self.tokens)
        self.scopes = []
        self.parents = {0: None}
        self.bindings = {0: {}}
        self.tainted = set()
        self.ptr_namespace_shadowed = False
        self.casts = {}  # token end -> (operand start, target); includes unresolved casts
        self.edits = []
        self.issues = []
        self.index_bindings()

    def type_at(self, start):
        """Recognize only primitive scalar or explicitly spelled raw pointer types."""
        words = self.words
        if start >= len(words):
            return None, start
        if words[start] in NUMERIC:
            return words[start], start + 1
        if words[start] != '*' or start + 2 >= len(words) or words[start + 1] not in ('mut', 'const'):
            return None, start + 1
        pos = start + 2
        if words[pos] == '*':
            inner, end = self.type_at(pos)
            return (f'*{words[start + 1]} {inner}', end) if inner else (None, end)
        if not IDENT.fullmatch(words[pos]) or words[pos] in ('fn', 'extern', 'ref', 'dyn'):
            return None, pos + 1
        pos += 1
        while pos + 1 < len(words) and words[pos] in ('.', '::') and IDENT.fullmatch(words[pos + 1]):
            pos += 2
        if pos < len(words) and words[pos] == '[':
            pos = self.pairs[pos] + 1
        return ''.join(words[start:start + 2]) + ' ' + ''.join(words[start + 2:pos]), pos

    def bind(self, scope, name, position, ty):
        self.bindings[scope].setdefault(name, []).append((position, ty))
        self.ptr_namespace_shadowed |= name == 'ptr'

    def index_bindings(self):
        stack = [0]
        for i, word in enumerate(self.words):
            self.scopes.append(stack[-1])
            if word == '{':
                scope = i + 1
                self.parents[scope] = stack[-1]
                self.bindings[scope] = {}
                stack.append(scope)
            elif word == '}':
                stack.pop()
        # These constructs introduce bindings this recognizer does not resolve.
        # Taint their enclosing scope, including earlier uses, rather than guess.
        for i, word in enumerate(self.words):
            if word in ('for', 'match', 'catch', 'select', 'with', '=>', '|', '||'):
                self.tainted.add(self.scopes[i])
            if word in ('let', 'const') and not (i and self.words[i - 1] == '*'):
                name = i + 1
                if name < len(self.words) and self.words[name] == 'mut':
                    name += 1
                if name + 1 >= len(self.words) or not IDENT.fullmatch(self.words[name]):
                    self.tainted.add(self.scopes[i])
                    continue
                if self.words[name + 1] not in (':', '='):
                    self.tainted.add(self.scopes[i])
                ty = None
                if self.words[name + 1] == ':':
                    ty, end = self.type_at(name + 2)
                    if end >= len(self.words) or self.words[end] != '=':
                        ty = None
                self.bind(self.scopes[i], self.words[name], name, None)
                if ty:
                    # Do not use a new binding's annotation to type its own
                    # initializer: it may read a shadowed outer binding.
                    last = end + 1
                    while last < len(self.words):
                        if self.words[last] in (';', '}'):
                            break
                        # Branches and postfix operations continue across
                        # newlines, including those inside comments. Keep the
                        # binding unknown through their operands as well.
                        if (last > end + 1 and self.words[last - 1] not in BINARY and
                                self.words[last - 1] not in ('if', 'else', 'unsafe', 'as', '.') and
                                self.words[last] not in ('else', '{', '(', '[', '.', '?', 'as') and
                                '\n' in self.source[self.tokens[last - 1].end:self.tokens[last].start]):
                            break
                        if self.words[last] in ('(', '[', '{'):
                            last = self.pairs[last]
                        last += 1
                    self.bind(self.scopes[i], self.words[name], last - 1, ty)
            if word != 'fn' or i + 2 >= len(self.words) or not IDENT.fullmatch(self.words[i + 1]):
                continue
            opening = i + 2
            generic = self.words[opening] == '['
            if generic:
                opening = self.pairs[opening] + 1
            if opening >= len(self.words) or self.words[opening] != '(':
                continue
            close = self.pairs[opening]
            body = close + 1
            if body < len(self.words) and self.words[body] == '->':
                body += 1
                while body < len(self.words) and self.words[body] not in ('{', ';', 'fn', 'extern', 'let'):
                    if self.words[body] in ('(', '['):
                        body = self.pairs[body]
                    body += 1
            if body >= len(self.words) or self.words[body] != '{':
                continue  # extern declaration, or unsupported return syntax
            scope = body + 1
            if generic:
                self.tainted.add(scope)
            param = opening + 1
            while param < close:
                end = param
                while end < close and self.words[end] != ',':
                    if self.words[end] in ('(', '[', '{'):
                        end = self.pairs[end]
                    end += 1
                name = param + (self.words[param] == 'mut')
                if name + 1 < end and self.words[name + 1] == ':':
                    ty, type_end = self.type_at(name + 2)
                    self.bind(scope, self.words[name], body, ty if type_end == end else None)
                else:
                    self.tainted.add(scope)
                param = end + 1
        # Aliases are resolved before built-in scalar names by the compiler.
        for i, word in enumerate(self.words[:-1]):
            if word in ('type', 'struct', 'enum') and self.words[i + 1] in NUMERIC:
                self.tainted.add(0)
            if word in ('type', 'struct', 'enum') and self.words[i + 1] == 'ptr':
                self.ptr_namespace_shadowed = True
            if word == 'import':
                end = i + 1
                while end < len(self.words) and '\n' not in self.source[self.tokens[end - 1].end:self.tokens[end].start]:
                    if self.words[end] in ('(', '[', '{'):
                        end = self.pairs[end]
                    end += 1
                self.ptr_namespace_shadowed |= 'ptr' in self.words[i + 1:end]
                if any(name in NUMERIC or name == '*' for name in self.words[i + 1:end]):
                    self.tainted.add(0)
        for i, word in enumerate(self.words):
            if word in ('impl', 'trait'):
                body = i + 1
                while body < len(self.words) and self.words[body] != '{':
                    body += 1
                if body < len(self.words):
                    self.tainted.add(body + 1)

    def context_unknown(self, position):
        scope = self.scopes[position]
        while scope is not None:
            if scope in self.tainted:
                return True
            scope = self.parents[scope]
        return False

    def lookup(self, name, position):
        scope = self.scopes[position]
        chain = []
        while scope is not None:
            if scope in self.tainted:
                return None
            chain.append(scope)
            scope = self.parents[scope]
        for scope in chain:
            candidates = [entry for entry in self.bindings[scope].get(name, []) if entry[0] < position]
            if candidates:
                return max(candidates)[1]
        return None

    def operand_start(self, end):
        if end in self.casts:
            return self.casts[end][0]
        if end <= 0:
            raise ReviewRequired('missing cast operand')
        last = end - 1
        word = self.words[last]
        if word in (')', ']', '}'):
            start = self.pairs[last]
            if word == '}' and start and self.words[start - 1] == 'unsafe':
                return start - 1
            if word in (')', ']') and start and (
                self.words[start - 1] in (')', ']') or
                IDENT.fullmatch(self.words[start - 1]) and self.words[start - 1] not in RESERVED
            ):
                return self.operand_start(start)
            return start
        if word == '?':
            return self.operand_start(last)
        if not (IDENT.fullmatch(word) or self.tokens[last].kind in ('number', 'quoted')):
            raise ReviewRequired('unsupported cast operand boundary')
        if last >= 2 and self.words[last - 1] == '.':
            return self.operand_start(last - 1)
        return last

    def infer(self, start, end):
        if end in self.casts and self.casts[end][0] == start:
            return self.casts[end][1]
        if start >= end:
            return None
        if self.words[start] == '(' and self.pairs[start] == end - 1:
            return self.infer(start + 1, end - 1)
        if end == start + 1:
            token = self.tokens[start]
            if token.kind == 'number':
                if not token.text.lower().startswith(('0x', '0o', '0b')) and re.search('[.eE]', token.text):
                    return 'float-literal'
                value = int(token.text.replace('_', ''), 0 if token.text.lower().startswith(('0x', '0o', '0b')) else 10)
                return 'int-literal' if value <= 9223372036854775807 else None
            return self.lookup(token.text, start)
        # Find the lowest precedence operator outside delimiters.
        split, depth = None, 0
        for i in range(start, end):
            word = self.words[i]
            if word in ('(', '[', '{'):
                depth += 1
            elif word in (')', ']', '}'):
                depth -= 1
            elif depth == 0 and i > start and word in BINARY:
                if self.words[i - 1] in BINARY or self.words[i - 1] == 'as':
                    continue
                if split is None or BINARY[word] <= BINARY[self.words[split]]:
                    split = i
        if split is not None:
            left, right = self.infer(start, split), self.infer(split + 1, end)
            if left == right and left in NUMERIC | {'int-literal', 'float-literal'}:
                return left
            # Mixed literal/typed arithmetic needs compiler contextual inference.
            return None
        if self.words[start] in ('-', '~'):
            if self.words[start] == '-' and end == start + 2 and self.tokens[start + 1].kind == 'number':
                digits = self.words[start + 1].replace('_', '')
                base = 0 if digits.lower().startswith(('0x', '0o', '0b')) else 10
                if not re.search('[.eE]', digits) or base == 0:
                    if int(digits, base) == 1 << 63:
                        return 'int-literal'
            return self.infer(start + 1, end)
        return None

    def width(self, ty):
        return self.pointer_width if ty in ('usize', 'isize') else int(ty[1:])

    def operation(self, source, target):
        if source is None or target is None:
            raise ReviewRequired('source or target type is not explicitly established')
        source = {'int-literal': 'i64', 'float-literal': 'f64'}.get(source, source)
        if source.startswith('*'):
            if target == 'usize':
                return 'builtin.addr', None
            if target.startswith('*'):
                return 'builtin.ptr_cast', target
            raise ReviewRequired('pointer/integer conversion requires an explicit address-width and bit policy')
        if target.startswith('*'):
            if source == 'usize':
                return 'ptr.from_addr', target
            raise ReviewRequired('from_addr requires usize; integer width/sign policy needs review')
        if source not in NUMERIC or target not in NUMERIC:
            raise ReviewRequired('non-numeric conversion requires review')
        sw, tw = self.width(source), self.width(target)
        if source == target:
            return 'builtin.to', target
        if sw is None or tw is None:
            raise ReviewRequired('target pointer width is unknown; supply --pointer-width')
        si, ti = not source.startswith('f'), not target.startswith('f')
        if si and ti:
            if sw == tw:
                op = 'to' if source[0] == target[0] else 'bitcast'
            elif tw < sw:
                op = 'truncate'
            elif source[0] == target[0] or source.startswith('u') and target.startswith('i'):
                op = 'to'
            else:
                op = 'lossy_to'
        elif source == 'f32' and target == 'f64':
            op = 'to'
        elif si and not ti and sw - (source[0] == 'i') <= (24 if target == 'f32' else 53):
            op = 'to'
        else:
            op = 'lossy_to'
        return 'builtin.' + op, target

    def rendered(self, start, end):
        result = self.source[start:end]
        for left, right, replacement in sorted(self.edits, reverse=True):
            if start <= left and right <= end:
                result = result[:left - start] + replacement + result[right - start:]
        return result

    def run(self):
        for i, token in enumerate(self.tokens):
            if token.kind == 'template' and '{' in token.text and re.search(r'\bas\b', token.text):
                self.issues.append({
                    'line': self.source.count('\n', 0, token.start) + 1,
                    'column': token.start - self.source.rfind('\n', 0, token.start),
                    'status': 'ambiguous', 'reason': 'template interpolation requires compiler analysis',
                })
            if token.text != 'as':
                continue
            issue = {'line': self.source.count('\n', 0, token.start) + 1,
                     'column': token.start - self.source.rfind('\n', 0, token.start),
                     'status': 'ambiguous'}
            try:
                start = self.operand_start(i)
                target, end = self.type_at(i + 1)
                source = self.infer(start, i)
                self.casts[end] = (start, target)
                issue.update(source_type=source, target_type=target)
                if self.context_unknown(i):
                    raise ReviewRequired('generic, pattern or closure scope requires compiler analysis')
                if start and self.words[start - 1] == 'new':
                    raise ReviewRequired('constructor expression requires compiler analysis')
                operation, argument = self.operation(source, target)
                if operation == 'ptr.from_addr' and self.ptr_namespace_shadowed:
                    raise ReviewRequired('ptr namespace may be shadowed; resolve before applying from_addr')
                left, right = self.tokens[start].start, self.tokens[end - 1].end
                original = self.rendered(left, self.tokens[i - 1].end)
                # Retain all whitespace and comments around the removed tokens,
                # including comments within raw pointer target syntax.
                trivia = self.source[self.tokens[i - 1].end:token.start]
                cursor = token.end
                for part in self.tokens[i + 1:end]:
                    trivia += self.source[cursor:part.start]
                    cursor = part.end
                suffix = f'[{argument}]' if argument else ''
                replacement = f'{operation}{suffix}({original}{trivia})'
                # An outer cast consumes any already rewritten inner casts.
                self.edits = [edit for edit in self.edits if not (left <= edit[0] and edit[1] <= right)]
                self.edits.append((left, right, replacement))
                issue.update(status='rewrite', replacement=replacement)
            except ReviewRequired as error:
                issue['reason'] = str(error)
            self.issues.append(issue)
        return self.rendered(0, len(self.source)), self.issues


def migrate(source, pointer_width=None):
    return Migration(source, pointer_width).run()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ('check', 'apply', 'report'):
        argv[0] = '--' + argv[0]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_mutually_exclusive_group()
    for mode in ('check', 'apply', 'report'):
        modes.add_argument('--' + mode, action='store_const', dest='mode', const=mode)
    parser.set_defaults(mode='check')
    parser.add_argument('--pointer-width', type=int, choices=(32, 64))
    parser.add_argument('paths', nargs='*', type=Path,
                        default=sorted((ROOT / 'compiler').glob('state*.keel')))
    args = parser.parse_args(argv)
    try:
        paths = set()
        for path in args.paths:
            if path.is_dir():
                paths.update(path.rglob('*.keel'))
            elif path.is_file():
                paths.add(path)
            else:
                raise OSError(f'not a file or directory: {path}')
        results = []
        # Analyze every input before applying anything; malformed input is fatal.
        for path in sorted(paths):
            if path.is_symlink():
                raise OSError(f'refusing symbolic link: {path}')
            source = path.read_bytes().decode('utf-8')
            output, issues = migrate(source, args.pointer_width)
            results.append((path, source, output, issues))
        if args.mode == 'apply':
            for path, source, output, _ in results:
                if source != output:
                    path.write_bytes(output.encode('utf-8'))
        report = [{'path': str(path), 'casts': issues} for path, _, _, issues in results]
        if args.mode == 'report':
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0
        for path, _, _, issues in results:
            for issue in issues:
                detail = issue.get('replacement', issue.get('reason'))
                print(f'{path}:{issue["line"]}:{issue["column"]}: {issue["status"]}: {detail}')
        return int(any(issue['status'] == 'ambiguous' or args.mode == 'check'
                       for _, _, _, issues in results for issue in issues))
    except (OSError, UnicodeError, ReviewRequired) as error:
        print(f'migrate_bc04_as: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
