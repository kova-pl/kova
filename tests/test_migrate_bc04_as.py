"""BC-04 migration CLI contracts and optional compiled state hash regressions."""

import argparse
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
STATE_SOURCES = tuple(sorted((ROOT / 'compiler').glob('state*.keel')))
SCRIPT = ROOT / 'scripts/migrate_bc04_as.py'
SPEC = importlib.util.spec_from_file_location('migrate_bc04_as', SCRIPT)
MIGRATION = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MIGRATION
SPEC.loader.exec_module(MIGRATION)
COMPILER = None


class MigrationTests(unittest.TestCase):
    def rewrite(self, source, expected, pointer_width=None):
        output, issues = MIGRATION.migrate(source, pointer_width)
        self.assertEqual(output, expected)
        self.assertTrue(issues)
        self.assertTrue(all(issue['status'] == 'rewrite' for issue in issues), issues)
        again, remaining = MIGRATION.migrate(output, pointer_width)
        self.assertEqual(again, output)
        self.assertEqual(remaining, [])

    def ambiguous(self, source):
        output, issues = MIGRATION.migrate(source)
        self.assertEqual(output, source)
        self.assertTrue(issues)
        self.assertTrue(all(issue['status'] == 'ambiguous' for issue in issues), issues)
        self.assertTrue(all(issue['reason'] for issue in issues))

    def test_numeric_domains(self):
        cases = [
            ('u8', 'i64', 'to'), ('i8', 'i64', 'to'),
            ('u64', 'i64', 'bitcast'), ('i64', 'u64', 'bitcast'),
            ('i64', 'u8', 'truncate'), ('u32', 'i16', 'truncate'),
            ('f32', 'f64', 'to'), ('u16', 'f32', 'to'),
            ('i32', 'f32', 'lossy_to'), ('f64', 'i64', 'lossy_to'),
            ('f64', 'f32', 'lossy_to'), ('i8', 'u64', 'lossy_to'),
        ]
        for source, target, operation in cases:
            with self.subTest(source=source, target=target):
                prefix = f'fn f(x: {source}) {{ return '
                self.rewrite(prefix + f'x as {target}' + ' }',
                             prefix + f'builtin.{operation}[{target}](x  )' + ' }')

    def test_qualified_builtins_do_not_call_user_conversion_functions(self):
        self.rewrite('fn to[T](x: T) -> T { return x }\nfn f(x: u8) { return x as i64 }',
                     'fn to[T](x: T) -> T { return x }\nfn f(x: u8) { return builtin.to[i64](x  ) }')

    def test_cast_precedes_unary_and_binary_operators(self):
        self.rewrite('fn f(x: i64, y: i64) { return -x + ~y as u8 * 3 }',
                     'fn f(x: i64, y: i64) { return -x + ~builtin.truncate[u8](y  ) * 3 }')
        self.rewrite('fn f(x: i64, y: i64) { return (x + y) as u8 }',
                     'fn f(x: i64, y: i64) { return builtin.truncate[u8]((x + y)  ) }')
        self.rewrite('fn f(x: i64) { return (-x) as u8 }',
                     'fn f(x: i64) { return builtin.truncate[u8]((-x)  ) }')

    def test_nested_and_chained_casts(self):
        self.rewrite('fn f(x: i64) { return (x as u8) as i64 }',
                     'fn f(x: i64) { return builtin.to[i64]((builtin.truncate[u8](x  ))  ) }')
        self.rewrite('fn f(x: i64) { return x as u8 as i64 }',
                     'fn f(x: i64) { return builtin.to[i64](builtin.truncate[u8](x  )  ) }')

    def test_literals_comments_strings_and_newlines_survive(self):
        source = ('// untouched x as u8\r\nfn f(x: i64) {\r\n'
                  ' let s = "x as u8 \\\" still quoted"\r\n let c = \'a\'\r\n'
                  ' return x /*before*/ as //after\r\n u8\r\n}\r\n')
        expected = source.replace('x /*before*/ as //after\r\n u8',
                                  'builtin.truncate[u8](x /*before*/  //after\r\n )')
        self.rewrite(source, expected)
        self.rewrite('let x = 0x12_ab as u8\n', 'let x = builtin.truncate[u8](0x12_ab  )\n')
        self.rewrite('let x = (-9223372036854775808) as u64\n',
                     'let x = builtin.bitcast[u64]((-9223372036854775808)  )\n')
        self.rewrite('let x = 2.5 as f32\n', 'let x = builtin.lossy_to[f32](2.5  )\n')
        text = '// v as i64\nlet s = "x as u8"\nlet c = \'a\'\n'
        self.assertEqual(MIGRATION.migrate(text), (text, []))

    def test_scoped_explicit_locals(self):
        source = ('fn f(x: i64) {\n let y: u8 = 1\n let a = y as i64\n'
                  ' { let x: u8 = 1\n let b = x as i64 }\n return x as u8\n}')
        expected = source.replace('y as i64', 'builtin.to[i64](y  )')
        expected = expected.replace('x as i64', 'builtin.to[i64](x  )')
        expected = expected.replace('x as u8', 'builtin.truncate[u8](x  )')
        self.rewrite(source, expected)

    def test_continued_initializer_does_not_activate_shadowing_annotation(self):
        for operator in ('+', '-', '*', '/', '%', '&', '^', '<<', '>>'):
            for continuation in ('\n ', ' // continued\r\n ', ' /* continued\n */ '):
                with self.subTest(operator=operator, continuation=continuation):
                    source = (f'fn f(x: i64) {{\n let x: u32 = 1 {operator}'
                              f'{continuation}2 {operator}{continuation}x as u32\n'
                              ' return x as i64\n}\n')
                    output, issues = MIGRATION.migrate(source)
                    self.assertEqual(output, source.replace('x as i64', 'builtin.to[i64](x  )'))
                    self.assertEqual([issue['status'] for issue in issues], ['ambiguous', 'rewrite'])
                    self.assertIsNone(issues[0]['source_type'])
                    self.assertTrue(issues[0]['reason'])
                    self.assertEqual(issues[1]['source_type'], 'u32')

    def test_multiline_branches_and_postfix_keep_initializer_binding_unknown(self):
        for gap in ('\n ', ' // continued\r\n ', ' /* continued\n */ '):
            initializers = (
                f'if flag {{ 0 as u32 }}{gap}else {{ x as u32 }}',
                f'if flag{gap}{{ 0 as u32 }}{gap}else{gap}if flag{gap}'
                f'{{ 1 as u32 }}{gap}else{gap}{{ x as u32 }}',
                f'produce{gap}(x as u32)',
                f'values{gap}[x as u32]',
                f'producer{gap}.{gap}convert{gap}(x as u32)',
                f'maybe{gap}?{gap}.{gap}convert{gap}(x as u32)',
                f'x{gap}as{gap}u32',
                f'(x as u32){gap}.{gap}combine{gap}(x as u32)',
            )
            for initializer in initializers:
                with self.subTest(initializer=initializer):
                    source = ('fn f(x: i64, flag: bool) {\n let x: u32 = '
                              + initializer + '\n return x as i64\n}\n')
                    output, issues = MIGRATION.migrate(source)
                    expected = source.replace('0 as u32', 'builtin.truncate[u32](0  )')
                    expected = expected.replace('1 as u32', 'builtin.truncate[u32](1  )')
                    expected = expected.replace('x as i64', 'builtin.to[i64](x  )')
                    self.assertEqual(output, expected)
                    for issue in issues[:-1]:
                        if issue['source_type'] is None:
                            self.assertEqual(issue['status'], 'ambiguous')
                            self.assertTrue(issue['reason'])
                        else:
                            self.assertEqual(issue['status'], 'rewrite')
                    self.assertTrue(any(issue['status'] == 'ambiguous' for issue in issues))
                    self.assertEqual(issues[-1]['source_type'], 'u32')
                    self.assertEqual(issues[-1]['status'], 'rewrite')

    def test_unknown_types_and_shadowing_are_not_guessed(self):
        for source in (
            'fn f(x: i64) { let x = unknown()\n return x as u8 }',
            'fn f(x: i64) { { let x = unknown()\n return x as u8 } }',
            'fn f() { let x = 1\n return x as u8 }',
            'fn f(x: NumberAlias) { return x as u8 }',
            'fn f(x: i64) { return x as NumberAlias }',
            'fn f[T](x: T) { return x as u8 }',
            'fn f[i64](x: i64) { return x as u8 }',
            'fn f(x: i64) { let x: u8 = x as u8 }',
            'fn f(x: i64) { for x in items { let y = x as u8 } }',
            'fn f(x: i64) { match value { Some(x) => x as u8 } }',
            'fn f(x: i64) { if let Some(x) = value { return x as u8 } }',
            'fn f(x: i64) { while let Some(x) = value { return x as u8 } }',
            'fn f(x: i64) { let g = |x| x as u8 }',
            'fn f(x: i64) { return object.x as u8 }',
            'fn f() { return tick() as u8 }',
            'fn f(x: i64) { return array[x] as u8 }',
            'fn f(x: i64) { return (x + 1) as u8 }',
            'let x = 18446744073709551615 as i64',
            'fn f(x: usize) { return x as i64 }',
            'fn f(x: bool) { return x as u8 }',
            'type i64 = u8\nfn f(x: i64) { return x as u16 }',
            'import types.{i64}\nfn f(x: i64) { return x as u16 }',
            'fn f(p: *mut u8) { return unsafe { p as *const fn(u8) -> u8 } }',
            'fn f(ptr: i64, x: usize) { return unsafe { x as *const u8 } }',
        ):
            with self.subTest(source=source):
                self.ambiguous(source)

    def test_templates_are_opaque_and_interpolated_casts_are_reported(self):
        for source in (
            'fn f(x: i64) { let s = f"{x as u8}" }',
            'fn f(x: i64) { let s = f"{call("x as u8", x as u8)}" }',
            'fn f[u8]() { return 1 as u8 }',
        ):
            self.ambiguous(source)
        source = 'let s = f"ordinary text as u8"'
        self.assertEqual(MIGRATION.migrate(source), (source, []))

    def test_parameters_with_nonprimitive_return_types(self):
        self.rewrite('fn f(x: i64) -> String { return x as u8 }',
                     'fn f(x: i64) -> String { return builtin.truncate[u8](x  ) }')
        self.ambiguous('let x: i64 = 1\nfn f(x: Alias) -> String { return x as u8 }')

    def test_pointer_operations_and_trivia(self):
        self.rewrite('fn f(p: *mut u8) { return unsafe { p as *const u32 } }',
                     'fn f(p: *mut u8) { return unsafe { builtin.ptr_cast[*const u32](p   ) } }')
        self.rewrite('fn f(p: *const u8) { return p as usize }',
                     'fn f(p: *const u8) { return builtin.addr(p  ) }')
        self.rewrite('fn f(a: usize) { return unsafe { a as *mut u8 } }',
                     'fn f(a: usize) { return unsafe { ptr.from_addr[*mut u8](a   ) } }')
        self.rewrite('fn f(p: *mut u8) { return unsafe { p /*a*/ as /*b*/ * /*c*/ const /*d*/ u32 } }',
                     'fn f(p: *mut u8) { return unsafe { builtin.ptr_cast[*const u32](p /*a*/  /*b*/  /*c*/  /*d*/ ) } }')
        self.ambiguous('fn f(a: i64) { return unsafe { a as *mut u8 } }')
        self.ambiguous('fn f(p: *mut u8) { return unsafe { p as i64 } }')
        self.rewrite('fn f(a: usize) { return a as u64 }',
                     'fn f(a: usize) { return builtin.to[u64](a  ) }', pointer_width=64)

    def test_ambiguous_outer_cast_does_not_undo_safe_inner_cast(self):
        output, issues = MIGRATION.migrate('fn f(x: i64) { return (x as u8) as Alias }')
        self.assertIn('(builtin.truncate[u8](x  )) as Alias', output)
        self.assertEqual([issue['status'] for issue in issues], ['rewrite', 'ambiguous'])

    def cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *map(str, args)],
                              capture_output=True, text=True, timeout=15)

    def test_cli_modes_preserve_bytes_and_are_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            original = b'// \xe4\xbf\x9d\xe7\x95\x99\r\nfn f(x: i64) { return x as u8 }\r\n'
            path.write_bytes(original)
            self.assertEqual(self.cli('check', path).returncode, 1)
            report = self.cli('--report', path)
            self.assertEqual(report.returncode, 0, report.stderr)
            cast, = json.loads(report.stdout)[0]['casts']
            self.assertEqual((cast['line'], cast['column']), (2, 25))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(self.cli('--apply', path).returncode, 0)
            migrated = path.read_bytes()
            self.assertEqual(migrated, original.replace(b'x as u8', b'builtin.truncate[u8](x  )'))
            self.assertEqual(self.cli('apply', path).returncode, 0)
            self.assertEqual(path.read_bytes(), migrated)
            self.assertEqual(self.cli('--check', path).returncode, 0)

    def test_cli_ambiguities_errors_and_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'input.keel'
            path.write_text('fn f(x: Alias) { return x as u8 }')
            self.assertEqual(self.cli('apply', root).returncode, 1)
            self.assertIn('ambiguous', self.cli('check', root).stdout)
            self.assertEqual(self.cli('check', root / 'missing').returncode, 2)
            safe = root / 'a.keel'
            safe.write_text('fn f(x: i64) { return x as u8 }')
            malformed = root / 'z.keel'
            malformed.write_text('fn f() { let x = "unterminated')
            self.assertEqual(self.cli('apply', root).returncode, 2)
            self.assertIn('x as u8', safe.read_text())

    def test_cli_continued_initializer_requires_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            original = (b'fn f(x: i64) {\r\n let x: u32 = 1 + // continued\r\n'
                        b' x as u32\r\n return x as i64\r\n}\r\n')
            path.write_bytes(original)
            self.assertEqual(self.cli('check', path).returncode, 1)
            report = self.cli('report', path)
            self.assertEqual(report.returncode, 0, report.stderr)
            initializer, later = json.loads(report.stdout)[0]['casts']
            self.assertEqual(initializer['status'], 'ambiguous')
            self.assertIsNone(initializer['source_type'])
            self.assertEqual(later['source_type'], 'u32')
            self.assertEqual(path.read_bytes(), original)
            expected = original.replace(b'x as i64', b'builtin.to[i64](x  )')
            for _ in range(2):
                applied = self.cli('apply', path)
                self.assertEqual(applied.returncode, 1, applied.stderr)
                self.assertIn('ambiguous', applied.stdout)
                self.assertEqual(path.read_bytes(), expected)

    def test_cli_multiline_else_initializer_requires_review(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'input.keel'
            original = (b'fn f(x: i64, flag: bool) {\r\n'
                        b' let x: u32 = if flag { 0 as u32 } // continued\r\n'
                        b' else { x as u32 }\r\n return x as i64\r\n}\r\n')
            path.write_bytes(original)
            self.assertEqual(self.cli('check', path).returncode, 1)
            report = self.cli('report', path)
            self.assertEqual(report.returncode, 0, report.stderr)
            literal, shadowed, later = json.loads(report.stdout)[0]['casts']
            self.assertEqual(literal['status'], 'rewrite')
            self.assertEqual(shadowed['status'], 'ambiguous')
            self.assertIsNone(shadowed['source_type'])
            self.assertTrue(shadowed['reason'])
            self.assertEqual(later['source_type'], 'u32')
            self.assertEqual(path.read_bytes(), original)
            expected = original.replace(b'0 as u32', b'builtin.truncate[u32](0  )')
            expected = expected.replace(b'x as i64', b'builtin.to[i64](x  )')
            for _ in range(2):
                applied = self.cli('apply', path)
                self.assertEqual(applied.returncode, 1, applied.stderr)
                self.assertIn('ambiguous', applied.stdout)
                self.assertEqual(path.read_bytes(), expected)

    def test_owned_state_has_no_legacy_casts(self):
        for path in STATE_SOURCES:
            with self.subTest(path=path.name):
                source = path.read_text(encoding='utf-8')
                self.assertEqual(MIGRATION.migrate(source), (source, []))

    def test_compiled_state_hashes_and_high_address_bits(self):
        if not COMPILER:
            self.skipTest('pass --compiler to run native Keel hash regression')
        source = '\n'.join(path.read_text(encoding='utf-8') for path in STATE_SOURCES)
        functions = []
        for name in ('sym_index_hash', 'pair_index_hash'):
            functions.append(re.search(r'fn ' + name + r'\([^\n]*\n.*?\n}', source, re.S).group())
        abi = (ROOT / 'compiler/runtime_abi.keel').read_text(encoding='utf-8')
        functions.append(re.search(r'fn str_len\([^\n]*\n.*?\n}', abi, re.S).group())
        mask = (1 << 64) - 1

        def signed(value):
            return value if value < 1 << 63 else value - (1 << 64)

        def pair(first, second):
            bits = (first * 1000003 + second) & mask
            bits = ((bits ^ (bits >> 30)) * 0xbf58476d1ce4e5b9) & mask
            bits = ((bits ^ (bits >> 27)) * 0x94d049bb133111eb) & mask
            return signed(bits ^ (bits >> 31))

        checks = []
        for first, second in ((0, 0), (1, 2), (-1, 7), (-(1 << 63), -1), ((1 << 63) - 1, 13)):
            checks.append(f'assert_eq(pair_index_hash({first}, {second}), {pair(first, second)})')
        for text in ('', 'a', 'hello', '高位'):
            bits = 14695981039346656037
            for byte in text.encode():
                bits = ((bits ^ byte) * 1099511628211) & mask
            checks.append(f'assert_eq(sym_index_hash("{text}"), {signed(bits)})')
        checks.extend([
            'let zero: usize = 0',
            'let pointer = unsafe { ptr.from_addr[*const void](~zero) }',
            'let handle = pointer.addr().to[u64]().bitcast[i64]()',
            'assert_eq(handle, -1)',
            f'assert_eq(pair_index_hash(handle, 7), {pair(-1, 7)})',
        ])
        legacy = '''
fn migrated_widen(x: u8) -> i64 { return x as i64 }
fn migrated_bits(x: i64) -> u64 { return x as u64 }
fn migrated_sum(x: i64, y: i64) -> u8 { return (x + y) as u8 }
fn migrated_precedence(x: i64) -> u8 { return ~x as u8 }
fn migrated_float(x: f64) -> i64 { return x as i64 }
fn migrated_address(p: *const u8) -> usize { return p as usize }
fn migrated_from(a: usize) -> *const u8 { return unsafe { a as *const u8 } }
fn migrated_pointer(p: *mut u8) -> *const u32 { return unsafe { p as *const u32 } }
'''
        migrated, issues = MIGRATION.migrate(legacy)
        self.assertTrue(all(issue['status'] == 'rewrite' for issue in issues), issues)
        checks.extend([
            'assert_eq(migrated_widen(255), 255)',
            'assert_eq(migrated_bits(-1), 18446744073709551615)',
            'assert_eq(migrated_sum(250, 7), 1)',
            'assert_eq(migrated_precedence(0), 255)',
            'assert_eq(migrated_float(-3.75), -3)',
            'assert_eq(migrated_address(migrated_from(~zero)), ~zero)',
            'let mutable_pointer = unsafe { ptr.from_addr[*mut u8](~zero) }',
            'assert_eq(migrated_pointer(mutable_pointer).addr(), ~zero)',
        ])
        harness = ('package tests.bc04.state\n'
                   'extern "c" fn keel_str_byte_at_known(s: String, length: i64, index: i64) -> i64\n'
                   'extern "c" fn keel_str_byte_len(s: String) -> i64\n'
                   + migrated + '\n'.join(functions) + '\n@test("state hash bit patterns")\n'
                   'fn state_hash_bit_patterns() -> void {\n'
                   + '\n'.join(checks) + '\n}\n')
        with tempfile.TemporaryDirectory(prefix='keel-bc04-hash-') as directory:
            path = Path(directory) / 'hash_test.keel'
            path.write_text(harness, encoding='utf-8')
            result = subprocess.run([COMPILER, 'test', path], cwd=ROOT,
                                    capture_output=True, encoding='utf-8', timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--compiler')
    args, remaining = parser.parse_known_args()
    COMPILER = args.compiler
    unittest.main(argv=[sys.argv[0], *remaining])
