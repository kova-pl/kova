"""KOV-2054: freeze observations separately from desired semantics."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PATTERNS = {
    'key_traits': r'\b(?:HashKey|BTreeKey|StableKey|StableHashKey)\b',
    'traits': r'\b(?:Eq|PartialOrd|Ord|Hash|Hasher|BuildHasher)\b',
    'methods': r'\b(?:eq|ne|cmp|partial_cmp|hash|equal|compare|stable_hash|stable_equal|derive_eq|derive_ord|derive_cmp|ordered_key_laws)\s*(?:\[|\()',
    'lookup': r'\b\w*(?:borrowed|prehash|_hashed|_bytes|fingerprint)\w*\s*(?:\[|\()',
    'lowering': r'emit_equal|structural_eq|Create[FI]Cmp|derive_eq|derive_ord',
}


def inventory():
    patterns = {key: re.compile(expr) for key, expr in PATTERNS.items()}
    paths = subprocess.check_output(['git', 'ls-files', '-z', '*.kova', 'compiler/*.cpp',
                                     'compiler/*.h', 'compiler/*.hpp'], cwd=ROOT).decode().split('\0')
    sites = {}
    for path in sorted(paths):
        if not path or path.startswith('tests/kov2054/'):
            continue
        for number, line in enumerate((ROOT / path).read_text(encoding='utf8', errors='replace').splitlines(), 1):
            for category, pattern in patterns.items():
                for match in pattern.finditer(line):
                    symbol = match.group().rstrip('[( ')
                    locations = sites.setdefault(category, {}).setdefault(symbol, {}).setdefault(path, [])
                    if not locations or locations[-1] != number:
                        locations.append(number)
    return sites


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('compiler', type=Path)
    parser.add_argument('--index', action='store_true', help='print lexical inventory only')
    args = parser.parse_args()
    if args.index:
        print(json.dumps(inventory(), sort_keys=True))
        return
    data = json.loads((HERE / 'inventory.json').read_text(encoding='utf8'))

    def invoke(command, name, *options, status=0):
        result = subprocess.run([args.compiler.resolve(), command, HERE / (name + '.kova'), *options],
                                cwd=ROOT, env=dict(os.environ, KEEL_FRONTEND_CACHE='0'),
                                capture_output=True, encoding='utf8', errors='replace', timeout=60)
        if result.returncode != status:
            raise SystemExit(f'{name}: exit {result.returncode}: {result.stderr[:1500]}')
        return result.stdout, result.stderr

    for name, cases in data['cases'].items():
        output, _ = invoke('run', name)
        actual = output.split()
        expected = [observed for label, spec, observed in cases]
        if actual != expected:
            raise SystemExit(f'{name}: expected baseline {expected}, got {actual}')
        for label, spec, observed in cases:
            if spec != observed:
                print(f'KNOWN GAP {label}: spec={spec}, observed={observed}')
        ir, _ = invoke('check', name, '--emit-llvm', '--opt=0')
        entry = re.search(r'^define void @kova_fn_main\(\).*?^}', ir, re.M | re.S)
        if not entry:
            raise SystemExit(f'{name}: missing LLVM entry')
        for scope, expression, count in data['ir'][name]:
            hits = re.findall(expression, entry.group() if scope == 'main' else ir)
            if len(hits) != count:
                raise SystemExit(f'{name}: {expression}: expected {count}, got {len(hits)}')
        print(f'PASS {name}: {len(cases)} values and LLVM dispatch')
    for name, diagnostic in data['negative'].items():
        output, errors = invoke('check', name, status=1)
        found = re.findall(r'\[E0201\] no method `([^`]+)` found for type `([^`]+)`', output + errors)
        if sorted(found) != sorted(map(tuple, diagnostic['observed'])):
            raise SystemExit(f'{name}: unexpected diagnostics: {found} {errors[:500]}')
        print(f'PASS {name}: {len(found)} missing methods')


if __name__ == '__main__':
    main()
