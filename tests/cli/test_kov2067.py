"""Default source and wire compatibility checks against the public compiler."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
IMPORTS = 'import std.derive.{Default, derive_default}\n'
PAIR = """
struct Good { n: i64 }
impl Default for Good { fn default() -> Self { return Good { n: 7 } } }
struct Bad { n: i64 }
@derive(Default)
struct Pair[A, B] { first: A, second: B }
"""
CHECKED = """
struct Positive { n: i64 }
impl Positive {
    fn try_new(n: i64) -> Result[Positive, String] {
        if n <= 0 { return Err("positive required") }
        return Ok(Positive { n: n })
    }
}
"""


def negatives():
    for variants in (
        'Admin, Guest', 'Payload(i64)', '@default Payload(i64)',
        '@default Payload { value: i64 }', '@default Guest, @default Admin',
        '@default @default Guest', '@default(1) Guest', '@default(value: true) Guest',
    ):
        yield f'@derive(Default)\nenum Role {{ {variants} }}', 'E0827', 'Role'
    for declaration in (
        '@default struct Bad { n: i64 }', 'struct Bad { @default n: i64 }',
        '@default enum Bad { A }', '@default fn bad() {}',
    ):
        yield declaration, 'E0827', 'unit enum variant'
    bad = 'struct Bad { n: i64 }\n'
    outer = '@derive(Default)\nstruct Outer { inner: Bad }'
    yield bad + outer, 'E0827', 'inner'
    yield bad + 'impl Bad { fn default() -> Self { return Bad { n: 1 } } }\n' + outer, 'E0827', 'inner'
    yield '@derive(Default)\nstruct Outer { result: Result[i64, String] }', 'E0827', 'result'
    yield PAIR + '@derive(Default)\nstruct Outer { pair: Pair[Good, Bad] }', 'E0827', 'pair'
    yield CHECKED + '@derive(Default)\nstruct Outer { amount: Positive }', 'E0827', 'amount'
    yield CHECKED.replace('struct Positive', '@derive(Default)\nstruct Positive'), 'E0827', 'Positive'
    yield '@invariant(self.n > 0)\n@derive(Default)\nstruct Positive { n: i64 }', 'E0827', 'Positive'
    yield """@derive(Default)
struct Value[T] { n: T }
impl Value[i64] {
    fn try_new(n: i64) -> Result[Value[i64], String] {
        if n <= 0 { return Err("positive required") }
        return Ok(Value[i64] { n: n })
    }
}""", 'E0827', 'Value'
    yield PAIR + 'fn main() { let _ = Good {} }', 'E0202', 'missing field n'
    yield PAIR + 'fn main() { let _ = Pair[Good, Bad].default() }', 'E0210', 'Bad'
    for declaration, target in (
        (PAIR, 'Pair[Good, Bad]'), (CHECKED, 'Positive'), ('', 'Result[i64, String]'),
        ('struct Flags { enabled: bool = true }', 'Flags'),
    ):
        yield declaration + f'\nfn main() {{ let _ = derive_default[{target}]() }}', 'E0210', target.replace(' ', '')
    yield '''@derive(Json)
struct Request { @json(default: true) result: Result[i64, String] }
fn main() { let _ = Request.from_json_typed("{}") }''', 'E0210', 'Result'


def main():
    compiler = Path(sys.argv[1]).resolve()

    def invoke(command, path, code=None, subject=None):
        result = subprocess.run(
            [compiler, command, path], cwd=path.parent, env=dict(os.environ, KEEL_FRONTEND_CACHE='0'),
            capture_output=True, text=True, timeout=240, encoding="utf-8",
        )
        diagnostic = result.stdout + result.stderr
        if code is None:
            assert result.returncode == 0, diagnostic
        else:
            assert result.returncode == 1 and any(
                code in line and subject in line and (code != 'E0210' or 'Default' in line)
                for line in diagnostic.splitlines()
            ), (code, subject, diagnostic)

    invoke('test', ROOT / 'tests/comptime_derive/default_sources_test.kova')
    with tempfile.TemporaryDirectory(prefix='kova-kov2067-') as folder:
        project = Path(folder)
        source = project / 'main.kova'
        for declaration, code, subject in negatives():
            source.write_text(IMPORTS + declaration + '\n', encoding="utf-8", newline='\n')
            try:
                invoke('check', source, code, subject)
            except AssertionError as error:
                raise AssertionError(declaration) from error

        (project / 'mod.kova').write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8", newline='\n')
        (project / 'domain.kova').write_text('''package domain
import std.derive.{Default}
pub struct NoDefault { pub value: i64 }
pub struct Good { pub value: i64 }
impl Default for Good { fn default() -> Self { return Good { value: 37 } } }
''', encoding="utf-8", newline='\n')
        header = 'package app\nimport domain.{Good, NoDefault}\n' + IMPORTS
        source.write_text(header + '''@derive(Default)
struct Outer { item: Good }
fn main() { assert(Outer.default().item.value == 37) }
''', encoding="utf-8", newline='\n')
        invoke('run', project)
        source.write_text(header + 'fn main() { let _ = derive_default[NoDefault]() }\n',
                          encoding="utf-8", newline='\n')
        invoke('check', project, 'E0210', 'NoDefault')
        source.write_text(header + '@derive(Default)\nstruct Outer { item: NoDefault }\n',
                          encoding="utf-8", newline='\n')
        invoke('check', project, 'E0827', 'item')
    print('KOV-2067 default source tests passed')


if __name__ == '__main__':
    main()
