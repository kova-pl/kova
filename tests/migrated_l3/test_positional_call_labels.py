import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


BASELINE = Path(__file__).with_name('positional_call_labels.json')
PAIR = 'fn pair(a: i64, b: i64) -> i64 { return a * 100 + b }'
CASES = {
    'positional': '1, 2',
    'matching': 'a: 1, b: 2',
    'unknown': 'foo: 1, bar: 2',
    'swapped': 'b: 1, a: 2',
    'duplicate': 'a: 1, a: 2',
    'mixed_tail': '1, b: 2',
    'mixed_head': 'a: 1, 2',
    'mut_positional': 'mut y, 2',
    'mut_after_label': 'a: mut y, 2',
    'mut_before_label': 'mut a: y, 2',
    'mut_neighbor': 'uid: x, mut y',
}


def fixtures():
    for name, args in CASES.items():
        definition, setup = PAIR, ''
        if name == 'mut_neighbor':
            definition = PAIR.replace('b: i64', 'mut b: i64')
            setup = 'let x: i64 = 1; let mut y: i64 = 2; '
        elif name.startswith('mut_'):
            definition = PAIR.replace('(a:', '(mut a:')
            setup = 'let mut y: i64 = 1; '
        yield name, definition, setup, f'pair({args})'
    yield 'method', 'struct Boxed { code: i64 }\nimpl Boxed { fn pair(self, a: i64, b: i64) -> i64 { return a * 100 + b } }', 'let obj = Boxed { code: 0 }; ', 'obj.pair(b: 1, a: 2)'
    yield 'generic', 'fn pair[T](a: T, b: i64) -> i64 { return (a as i64) * 100 + b }', '', 'pair[i64](b: 1, a: 2)'
    yield 'pointer', PAIR, 'let callback: fn(i64, i64) -> i64 = pair; ', 'callback(b: 1, a: 2)'
    yield 'closure', '', 'let callback = |a: i64, b: i64| -> i64 { a * 100 + b }; ', 'callback(b: 1, a: 2)'
    yield 'fields', 'struct Pair { a: i64, b: i64 }', 'let obj = Pair { b: 1, a: 2 }; ', '(obj.a * 100 + obj.b)'
    yield 'constructor', 'enum Pair { Values(i64, i64) }', 'let obj = Pair.Values(a: 1, b: 2); ', '0'
    yield 'default_parameter', 'fn value(a: i64 = 1) -> i64 { return a }', '', 'value()'
    yield 'type_overload', 'fn value(a: i64) -> i64 { return a }\nfn value(a: bool) -> i64 { return 0 }', '', 'value(1)'


def probe(exe, folder, name, definition, setup, expr):
    folder.mkdir()
    source = f'{definition}\nfn main() -> i32 {{ {setup}return {expr} as i32 }}\n'
    path = folder / 'main.kova'
    binary = folder / ('main.exe' if os.name == 'nt' else 'main')

    def run(*command):
        return subprocess.run(command, cwd=folder, capture_output=True, text=True,
                              encoding='utf8', timeout=120)

    path.write_text(source, encoding='utf8')
    fmt = run(exe, 'fmt', path)
    formatted = path.read_text(encoding='utf8')
    path.write_text(source, encoding='utf8')
    check = run(exe, 'check', path, '--format=json')
    diagnostics = json.loads(check.stdout)['targets'][0]['diagnostics']
    for diagnostic in diagnostics:
        for key in ('file', 'package'):
            diagnostic.pop(key, None)
    target = 'Pair { b: 1, a: 2 }' if name == 'fields' else expr
    if name == 'constructor':
        target = 'Pair.Values(a: 1, b: 2)'
    build = run(exe, 'build', path, '-o', binary)
    result = {
        'file': f'{name}/main.kova', 'source': source,
        'span': [len(source.splitlines()), source.splitlines()[-1].index(target) + 1, len(target)],
        'fmt': fmt.returncode, 'formatted': formatted,
        'check': check.returncode, 'diagnostics': diagnostics,
        'build': build.returncode,
    }
    if build.returncode == 0:
        result['exit'] = run(binary).returncode
        result['bindings'] = list(divmod(result['exit'], 100))
    else:
        result['build_error'] = (build.stdout + build.stderr).replace('\\', '/').replace(folder.as_posix(), name)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('compiler', type=Path)
    parser.add_argument('--record', type=Path)
    options = parser.parse_args()
    exe = options.compiler.resolve()
    with tempfile.TemporaryDirectory() as temp:
        actual = {name: probe(exe, Path(temp) / name, name, *case)
                  for name, *case in fixtures()}
    if options.record:
        options.record.write_text(json.dumps(actual, indent=2) + '\n', encoding='utf8')
        return
    expected = json.loads(BASELINE.read_text(encoding='utf8'))
    failures = [name for name in actual.keys() | expected.keys()
                if actual.get(name) != expected.get(name)]
    for name in failures:
        print(name, actual.get(name))
    if failures:
        raise SystemExit(f'{len(failures)} baseline differences')
    print(f'{len(actual)} call label cases passed')


if __name__ == '__main__':
    main()
