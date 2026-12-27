import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = os.environ.get('KOVA_BIN', str(ROOT / 'build' / 'kova'))
LITERAL = 'let item = Positive { value: 0 }'
WRITE = 'let mut item = valid()\n    item.value = 0'
PROJECT = 'let mut item = valid()\n    clear(mut item.value)'
CASES = {
    'constructor': 'let item = valid()',
    'same_package_literal': LITERAL,
    'cross_package_literal': LITERAL,
    'field_default': 'let item = Positive {}',
    'direct_write': WRITE,
    'same_package_write': WRITE,
    'mutable_projection': PROJECT,
    'same_package_projection': PROJECT,
    'derive_default': 'let item = Positive.default()',
    'zero_initialization': 'let item = Positive {}',
    'generated_literal': LITERAL,
    'generated_factory': 'let item = generated()',
    'unsafe_write': 'let mut item = valid()\n    unsafe { item.value = 0 }',
}


def probe(name, statement):
    same = name.startswith('same_package_')
    field = 'value: i64 = 0' if name == 'field_default' else 'value: i64'
    derive = 'import std.derive.{Default}\n@derive(Default)\n' if name == 'derive_default' else ''
    library = f'''package domain
{derive}pub struct Positive {{ {field}, }}
pub fn valid() -> Positive {{ return Positive {{ value: 1 }} }}
pub fn observe(item: Positive) -> i64 {{ return item.value }}
'''
    if name == 'generated_factory':
        library += 'pub fn generated() -> Positive { return Positive { value: 0 } }\n'
    header = library if same else 'package app\nimport lib\n'
    program = f'''{header}fn clear(mut value: i64) {{ value = 0 }}
fn main() -> i64 {{
    {statement}
    let observed = observe(item)
    if observed == 0 {{ println("invalid") }} else if observed == 1 {{ println("valid") }} else {{ return 2 }}
    return 0
}}
'''
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        if not same:
            (base / 'lib.kova').write_text(library, encoding='utf-8')
        (base / 'main.kova').write_text(program, encoding='utf-8')

        def invoke(*args):
            return subprocess.run([KOVA, *args, 'main.kova'], cwd=base, capture_output=True,
                                  text=True, encoding='utf-8', timeout=60)

        check = invoke('check', '--format=json')
        return check, invoke('run') if check.returncode == 0 else None


class ConstructionMatrix(unittest.TestCase):
    def test_matrix(self):
        matrix = json.loads((HERE / 'matrix.json').read_text(encoding='utf-8'))
        self.assertEqual(set(matrix), set(CASES) | {'raw_ffi'})
        self.assertEqual(matrix['raw_ffi']['status'], 'uncovered')
        self.assertIsNone(matrix['raw_ffi']['invalid_instance'])
        self.assertEqual(matrix['raw_ffi']['responsible'], 'unsafe_boundary')
        for name, statement in CASES.items():
            with self.subTest(case=name):
                row = matrix[name]
                self.assertIn(row['responsible'], {'compiler', 'module_author', 'unsafe_boundary'})
                check, run = probe(name, statement)
                if row['status'] == 'blocked':
                    self.assertIs(row['invalid_instance'], False)
                    self.assertEqual(check.returncode, 1, check)
                    targets = json.loads(check.stdout)['targets']
                    errors = [dict(error, file=Path(error['file']).name)
                              for target in targets for error in target['diagnostics']]
                    self.assertEqual(errors, [dict(row['diagnostic'], file='main.kova',
                                                   severity='error', package='app')])
                else:
                    self.assertEqual(check.returncode, 0, check)
                    self.assertEqual(run.returncode, 0, run)
                    self.assertEqual(run.stdout, row['stdout'], run)
                    invalid = name != 'constructor'
                    self.assertEqual(run.stdout, 'invalid\n' if invalid else 'valid\n')
                    self.assertIs(row['invalid_instance'], invalid)
                    self.assertEqual(row['status'], 'open' if invalid else 'control')


if __name__ == '__main__':
    unittest.main()
