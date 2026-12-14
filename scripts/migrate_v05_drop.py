#!/usr/bin/env python3
"""Move legacy @unique destructors to Drop. Review reported calls by receiver type.

--check exits 1 for pending edits and 0 otherwise. Ambiguous calls are advisory
in both modes. Pass directories to include sibling impls from the same package.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

# Keep character offsets and newlines intact for edits and diagnostics.
TRIVIA = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.S)
DECL = re.compile(r'((?:@\w+(?:\([^)]*\))?\s*)+)(?:pub\s+)?(?:struct|enum)\s+(\w+)')
IMPL = re.compile(r'\bimpl\s*(\[[^{}]*?\])?\s*(Drop\s+for\s+)?(\w+)\s*(\[[^{}]*?\])?\s*\{')
DESTROY = re.compile(r'\b(?:pub\s+)?fn\s+destroy\s*\(\s*move\s+self\s*\)\s*(?:->\s*void\s*)?\{')
BRACES = re.compile('[{}]')
CALL = re.compile(r'\.\s*destroy\s*\(\s*\)')


def mask(source):
    return TRIVIA.sub(lambda m: re.sub(r'[^\n]', ' ', m[0]), source)


def closing(code, opening):
    depth = 0
    for token in BRACES.finditer(code, opening):
        depth += 1 if token[0] == '{' else -1
        if depth == 0:
            return token.end()
    raise ValueError("unbalanced impl body")


def owners(files):
    unique, excluded = set(), set()
    for code in files:
        for attrs, name in DECL.findall(code):
            if re.search(r'@unique\b', attrs):
                (excluded if re.search(r'@(?:must_use|linear)\b', attrs) else unique).add(name)
        for impl in IMPL.finditer(code):
            if impl[2] or re.search(r'\bfn\s+drop\s*\(', code[impl.end():closing(code, impl.end()-1)]):
                excluded.add(impl[3])
    return unique - excluded


def migrate(source, eligible):
    code = mask(source)
    edits = []
    for impl in IMPL.finditer(code):
        if impl[2] or impl[3] not in eligible:
            continue
        end = closing(code, impl.end()-1)
        method = DESTROY.search(code, impl.end(), end)
        if not method:
            continue
        stop = closing(code, method.end()-1)
        start = method.start()
        # Carry attached attributes and documentation with the method.
        line = source.rfind('\n', 0, start) + 1
        if line >= impl.end() and not source[line:start].strip():
            start = line
            while start > impl.end():
                prev = source.rfind('\n', 0, start-1) + 1
                if prev < impl.end() or not source[prev:start].lstrip().startswith(('//', '@')):
                    break
                start = prev
        prefix = source[start:method.start()] or '    '
        body = source[method.end()-1:stop]
        header = f"impl{impl[1] or ''} Drop for {impl[3]}{impl[4] or ''}"
        drop = f"{header} {{\n{prefix}fn drop(move self) -> void {body}\n}}"
        before = source[impl.end():start].rstrip()
        after = source[stop:end-1].lstrip('\n')
        if before.strip() or after.strip():
            block = source[impl.start():impl.end()] + before
            if after.strip():
                block += ('\n\n' if before.strip() else '\n') + after.rstrip()
            # A target-gated owner may not exist on other platforms.
            cfg = re.search(r'(?m)(?:^@cfg\([^\n]*\)\n)+\Z', source[:impl.start()])
            if cfg:
                drop = cfg[0] + drop
            drop = block + '\n}\n\n' + drop
        edits.append((impl.start(), end, drop))
    for start, end, replacement in reversed(edits):
        source = source[:start] + replacement + source[end:]
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--apply', action='store_true')
    parser.add_argument('paths', nargs='+', type=Path)
    args = parser.parse_args()
    paths = set()
    for path in args.paths:
        if path.is_dir():
            paths.update(path.rglob('*.kova'))
        elif path.is_file() and path.suffix == '.kova':
            paths.add(path)
        else:
            parser.error(f"expected a .kova file or directory: {path}")
    groups = {}
    for path in sorted(paths):
        source = path.read_bytes().decode()
        package = re.search(r'(?m)^\s*package\s+([\w.]+)', mask(source))
        key = (path.parent, package[1] if package else path)
        groups.setdefault(key, {})[path] = source
    changed = 0
    for files in groups.values():
        try:
            eligible = owners(map(mask, files.values()))
            for path, source in files.items():
                newline = '\r\n' if '\r\n' in source else '\n'
                result = migrate(source.replace('\r\n', '\n'), eligible).replace('\n', newline)
                report = result if args.apply else source
                for call in CALL.finditer(mask(report)):
                    line = report.count('\n', 0, call.start()) + 1
                    print(f'{path}:{line}: review .destroy() for migrated owners; use .drop()')
                if result != source:
                    print(f'{path}: migrate to Drop')
                    changed += 1
                    if args.apply:
                        path.write_bytes(result.encode())
        except ValueError as error:
            parser.error(f'{path}: {error}')
    return int(args.check and changed > 0)


if __name__ == '__main__':
    raise SystemExit(main())
