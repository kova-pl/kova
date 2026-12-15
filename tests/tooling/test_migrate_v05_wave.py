"""Regression tests for the v0.5 wave migration tool."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/migrate_v05_wave.py'
sys.path.insert(0, str(ROOT / 'scripts'))
import migrate_v05_wave as wave


def migrate(source, records=(), enabled=wave.RULES):
    return wave.migrate(source, Path('/tmp/example.kova'), set(enabled), set(), records)


class MigrationTests(unittest.TestCase):
    def test_fixed_arrays_and_values(self):
        src = '''type Grid = [[u8; 4]; 2]
struct S { field: [Option[i64]; 8], other: Vec[[u8; 4]] }
enum E { Data([u8; 4]) }
fn f(arg: [u8; 4]) -> [u8; 8] {
 let buf = [0; 64]
 let item = Thing { buf: [0; 64], other: [value; 4] };
 let x = value as [u8; 4]
 return [0u8; 16]
}
'''
        result, _ = migrate(src)
        for expected in ('type Grid = [2][4]u8', 'field: [8]Option[i64]', 'Vec[[4]u8]', 'Data([4]u8)', 'arg: [4]u8', '-> [8]u8', 'as [4]u8', '[0; 64]', 'other: [value; 4]', '[0u8; 16]'):
            self.assertIn(expected, result)

    def test_generic_array_signatures(self):
        for src in ('fn convert[T, U](data: *const [u8; 4]) {}',
                    'struct Buffer[T, U] { data: [u8; 4] }',
                    'enum Payload[T, U] { Data([u8; 4]) }'):
            self.assertEqual(migrate(src)[0], src.replace('[u8; 4]', '[4]u8'))

    def test_qualified_array_signatures(self):
        for name, elem in (('Reader.read', 'u8'), ('Reader.read[T]', 'T'), ('Foo.Bar.baz[T]', 'u8')):
            with self.subTest(name=name):
                src = f'fn {name}(data: [{elem}; 4]) {{}}'
                expected = f'fn {name}(data: [4]{elem}) {{}}'
                self.assertEqual(migrate(src)[0], expected)
                self.assertEqual(migrate(expected)[0], expected)
        call = 'Reader.read(data: [value; 4])'
        self.assertEqual(migrate(call)[0], call)

    def test_array_declaration_segments(self):
        src = ('let item = Thing { a: if let Some(x) = y { x } else { 0 }, b: [0; 4], '
               'c: { let z = 2; z }, d: ([value; 4], 1) }')
        self.assertEqual(migrate(src)[0], src)

    def test_array_type_constructors(self):
        for wrapper in ('*const {}', '*mut {}', '[]{}', '[]mut {}', '({}, i64)',
                        '(i64, {})', '(*const []mut {}, i64)'):
            src = 'let mut x: ' + wrapper.format('[u8; 4]') + ' = init()'
            expected = src.replace('[u8; 4]', '[4]u8')
            self.assertEqual(migrate(src)[0], expected)
            self.assertEqual(migrate(expected)[0], expected)

    def test_try_expressions(self):
        src = '''let a = try foo(a, b);
let b = try self.read(buf);
let c = try unsafe { f() };
let d = try a + b;
let e = try -f();
let f = try try f();
let g = try x as Foo;
let h = try_with_capacity(2);
let i = obj.try_with_capacity(2);
'''
        result, _ = migrate(src)
        for expected in ('foo(a, b)?', 'self.read(buf)?', 'unsafe { f() }?', 'a? + b', '(-f())?', '(f()?)?', '(x as Foo)?', 'try_with_capacity(2)', 'obj.try_with_capacity(2)'):
            self.assertIn(expected, result)

    def test_try_unary_boundaries(self):
        for before, after in (
            ('if try manifest_take(r, close) { return Ok(id) }', 'if manifest_take(r, close)? { return Ok(id) }'),
            ('while try lkp_take_form(c, "ctx") { body }', 'while lkp_take_form(c, "ctx")? { body }'),
            ('match try f() { x => x }', 'match f()? { x => x }'),
            ('if try fetch_package_digest(cached, true) != hash { fail() }',
             'if fetch_package_digest(cached, true)? != hash { fail() }'),
            ('try (a + b).read()[i].x == hash', '(a + b).read()[i].x? == hash'),
            ('try Reader { fd: fd }.read()', 'Reader { fd: fd }.read()?'),
            ('if (try Reader { fd: fd }.read()) {}', 'if (Reader { fd: fd }.read()?) {}'),
            ('while try ready { tick() }', 'while try ready { tick() }'),
            ('try f()?', '(f()?)?'),
            ('try try f(try g())', '(f(g()?)?)?'),
        ):
            with self.subTest(before=before):
                self.assertEqual(migrate(before)[0], after)
                self.assertEqual(migrate(after)[0], after)

    def test_literals_and_comments_are_opaque(self):
        src = '''// try foo(); Vec.create(); [u8; 4]
/* try foo(); /* nested */ Vec.create(); */
let a = "try foo() Vec.create() [u8; 4]";
let b = r#"try foo() " Vec.create()"#;
let c = f"literal {foo(\"try\")} Vec.create()";
let d = 'x';
'''
        self.assertEqual(migrate(src)[0], src)

    def test_constructor_allowlist(self):
        src = 'Vec.create(); Bytes.create(); Arena.create(); fs.create(); ArenaMgr.create(); x.Vec.create();\n'
        result, _ = migrate(src)
        self.assertEqual(result, 'Vec.new(); Bytes.new(); Arena.new(); fs.create(); ArenaMgr.create(); x.Vec.create();\n')
        self.assertEqual(wave.migrate(src, Path('/tmp/example.kova'), set(wave.RULES), {'ArenaMgr'}, ())[0].count('ArenaMgr.new()'), 1)

    def test_bytes_classification(self):
        src = '''let a = Bytes.owned_with_capacity(16);
let b = try Bytes.owned_with_capacity(16);
let c = Bytes.owned_with_capacity(16) catch error;
let d = Bytes.owned_with_capacity(n);
let e = Bytes.owned_with_capacity(8)?;
let f = (Bytes.owned_with_capacity(8))?;
'''
        result, reports = migrate(src)
        self.assertIn('a = Bytes.owned_with_capacity(16)', result)
        self.assertIn('b = Bytes.try_with_capacity(16)?', result)
        self.assertIn('c = Bytes.try_with_capacity(16) catch', result)
        self.assertIn('d = Bytes.owned_with_capacity(n)', result)
        self.assertIn('e = Bytes.try_with_capacity(8)?', result)
        self.assertIn('f = (Bytes.try_with_capacity(8))?', result)
        self.assertEqual([r['classification'] for r in reports], ['ambiguous', 'fallible', 'fallible'] * 2)
        self.assertNotIn('Bytes.with_capacity', result)

    def test_bytes_expected_type(self):
        call = 'Bytes.owned_with_capacity(16)'
        for context in ('fn f() -> Result[Bytes, BytesErr] { return (%) }',
                        'fn f() -> Result[Bytes, BytesErr] { % }',
                        'let mut b: Result[Bytes, BytesErr] = %'):
            src = context.replace('%', call)
            output, reports = migrate(src)
            self.assertEqual(output, src.replace('owned_', 'try_'))
            self.assertEqual(reports[0]['classification'], 'fallible')
        for src, expected in [('let b: Bytes = ' + call, 'infallible'),
                              ('try other(); let b = ' + call, 'ambiguous'),
                              ('consume[Bytes](' + call + ')?', 'ambiguous'),
                              ('return wrap(' + call + ')?', 'ambiguous')]:
            output, reports = migrate(src, enabled=['bytes'])
            self.assertEqual(output, src)
            self.assertEqual(reports[0]['classification'], expected)

    def test_diagnostics_json_agent_text_and_scope(self):
        src = 'fn f() {\n let value = 1;\n { let value = 2; value = 3; }\n value = 4;\n}\n'
        with tempfile.TemporaryDirectory() as tmp:
            diag = Path(tmp) / 'diagnostics'
            msg = 'cannot assign through immutable variable or field `value` — declare `let mut value`'
            diag.write_text(json.dumps({'file': '/tmp/example.kova', 'diagnostics': [{'line': 4, 'col': 2, 'message': msg}]}))
            output, _ = migrate(src, wave.parse_diagnostics(diag))
            self.assertIn(' let mut value = 1;', output)
            self.assertIn('{ let value = 2;', output)
            diag.write_text(json.dumps({'loc': '/tmp/example.kova:3:19', 'msg': msg}) + '\n' + json.dumps({'schema': 'kova.agent/1'}))
            output, _ = migrate(src, wave.parse_diagnostics(diag))
            self.assertIn('{ let mut value = 2;', output)
            diag.write_text('/tmp/example.kova:4:2: error E0203: ' + msg + '\n')
            output, _ = migrate(src, wave.parse_diagnostics(diag))
            self.assertIn(' let mut value = 1;', output)
            self.assertNotIn('.clone()', output)
            shadow = 'fn f() { let value = 1; { let mut value = 2; value = 3; } }'
            diag.write_text('/tmp/example.kova:1:47: error: ' + msg + '\n')
            self.assertEqual(migrate(shadow, wave.parse_diagnostics(diag))[0], shadow)

    def test_diagnostic_shadow_boundaries(self):
        def diagnose(body):
            src = 'fn f() { let x = 0; ' + body + ' }'
            record = ('/tmp/example.kova', 1, src.index('x = 9') + 1, 'x')
            return src, migrate(src, [record])

        for body in ('for x in 0..n { x = 9 }', 'if let Some(x) = y { x = 9 }',
                     'match y { Some(x) => { x = 9 }, None => {} }',
                     'match y { Some(x) => x = 9, None => {} }',
                     '{ let S { x } = y; x = 9 }', 'if let S { x } = y { x = 9 }',
                     'while let S { inner: T { x } } = y { x = 9 }',
                     'if let x = y { x = 9 }', '{ let (x, y) = pair; x = 9 }'):
            with self.subTest(body=body):
                src, (output, reports) = diagnose(body)
                self.assertEqual(output, src)
                self.assertEqual(reports[0]['status'], 'ambiguous')
        for body in ('for x in xs {} x = 9', 'if let Some(x) = y {} else { x = 9 }',
                     'if let S { x } = y {} x = 9', '{ let S { x } = y } x = 9',
                     'match y { Some(x) => {}, None => { x = 9 } }'):
            src, (output, reports) = diagnose(body)
            self.assertEqual(output, src.replace('let x', 'let mut x'))
            self.assertFalse(reports)
        src, (output, reports) = diagnose('for x in xs { let x = 1; x = 9 }')
        self.assertEqual(output, src.replace('let x = 1', 'let mut x = 1'))
        self.assertFalse(reports)

    def test_idempotence_and_cli(self):
        src = 'fn f(x: [u8; 4]) { let x = try Vec.create(); }\n'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.kova'
            path.write_text(src)
            def run(*args):
                return subprocess.run([sys.executable, str(SCRIPT), *args, str(path)], text=True, capture_output=True, timeout=20)
            self.assertEqual(run('--check').returncode, 1)
            self.assertEqual(run('--write').returncode, 0)
            once = path.read_text()
            self.assertIn('[4]u8', once)
            self.assertIn('Vec.new()?', once)
            self.assertEqual(run('--check', '--diff').returncode, 0)
            self.assertEqual(run('--write').returncode, 0)
            self.assertEqual(path.read_text(), once)
            self.assertFalse(json.loads(run('--json').stdout)['files'][0]['changed'])
            self.assertNotIn('.clone()', once)


if __name__ == '__main__':
    unittest.main()
