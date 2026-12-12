import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/codemod_v047_syntax_prune.py'
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location('codemod_v047', SCRIPT)
codemod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(codemod)


class CodemodTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, '-B', str(SCRIPT), *map(str, args)],
                              cwd=ROOT, text=True, capture_output=True)

    def test_safe_edits_and_idempotence(self):
        source = ('extern "c" fn f(x: Vec[Map[str, string]], text: String) -> str {\n'
                  '  let n = text.len\n  @sample(key=1)\n}\n')
        expected = ('extern "C" fn f(x: Vec[Map[String, String]], text: String) -> String {\n'
                    '  let n = text.len()\n  @sample(key:1)\n}\n')
        output, issues, _ = codemod.analyze(source)
        self.assertEqual(expected, output)
        self.assertEqual({'extern_c', 'string_type', 'len_property', 'annotation_equals'},
                         {i['rule'] for i in issues})
        self.assertEqual(output, codemod.analyze(output)[0])

    def test_protected_text_and_identifiers(self):
        source = '''// x.len extern "c" str
/* x.len /* str */ own Foo */
let a = "x.len extern \\\"c\\\" str"
let b = r#" x.len "quoted" str "#
let c = r"x.len str"
let d = 'x'
let e = f"literal x.len {foo.len}"
import std.str
let str_eq = std.str
struct S { len: i64, str: String }
let value = S { len: 1, str: thing }
value.len = 3
value.len()
let read = value.len
fn f() { call(arg: str) }
'''
        self.assertEqual((source, [], None), codemod.analyze(source))
        output, issues, _ = codemod.analyze(source, audit_ambiguous_lengths=True)
        self.assertEqual(source, output)
        self.assertEqual(['len_property'], [i['rule'] for i in issues])

    def test_review_items_do_not_change_source(self):
        samples = {
            'ownership': 'let p: own Thing = value',
            'bind': 'let p = bind[Thing](x: 1)',
            'header': 'let x: [hdr:4] Thing = value',
            'tick': 'select { tick(10) => 1 }',
            'lazy_import': 'lazy import std.io',
            'unwrap_or': 'let x = value.unwrap_or(1)',
            'with': 'with (arena) { run() }',
            'meta_fields': 'for f in meta.fields[T]() { run() }',
            'export_alias': '@export(symbol: "foo")\nfn f() {}',
        }
        for rule, source in samples.items():
            with self.subTest(rule=rule):
                output, issues, _ = codemod.analyze(source)
                self.assertEqual(source, output)
                self.assertIn(rule, {i['rule'] for i in issues if i['status'] == 'review'})
                self.assertEqual(output, codemod.analyze(output)[0])

    def test_canonical_spellings_and_non_timer_tick(self):
        source = '''@export("ffi")
fn f(a: *mut T, b: *const T, c: *T) {
    let own = tick(1)
    let same = (value == own)
    let x = std.meta.fields(comptime T)
}
'''
        output, issues, _ = codemod.analyze(source)
        self.assertEqual(source.replace('c: *T', 'c: *const T'), output)
        self.assertEqual(['pointer'], [item['rule'] for item in issues])

    def test_skip_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / 'obs_runtime_contract_negotiate.kova'
            negative = root / 'sample_neg_case.kova'
            fail = root / 'sample_fail_case.kova'
            fixture = root / 'compile_fail' / 'input.kova'
            fixture.parent.mkdir()
            ignored = root / 'ignored.kova'
            good.write_text('let xs: String = value\nlet n = xs.len\n')
            negative.write_text('xs.len\n')
            fail.write_text('xs.len\n')
            fixture.write_text('extern "c" fn fail()\n')
            ignored.write_text('// codemod-ignore\nxs.len\n')
            check = self.run_cli('--check', '--paths', root, '--json')
            self.assertEqual(check.returncode, 1, check.stderr)
            result = json.loads(check.stdout)
            self.assertEqual(1, result['counts']['len_property']['edit'])
            self.assertEqual(4, sum('skipped' in f for f in result['files']))
            audit = self.run_cli('--report-audit', '--paths', root, '--json')
            self.assertEqual(audit.returncode, 0)
            self.assertEqual('let xs: String = value\nlet n = xs.len\n', good.read_text())
            written = self.run_cli('--write', '--paths', root)
            self.assertEqual(written.returncode, 0, written.stdout)
            self.assertEqual('let xs: String = value\nlet n = xs.len()\n', good.read_text())
            self.assertEqual('xs.len\n', negative.read_text())
            self.assertEqual('xs.len\n', fail.read_text())
            self.assertEqual('extern "c" fn fail()\n', fixture.read_text())
            self.assertEqual('// codemod-ignore\nxs.len\n', ignored.read_text())
            self.assertEqual(0, self.run_cli('--check', '--paths', root).returncode)

    def test_slice_reads_require_review_in_check_and_write(self):
        source = '''struct Record { len: i64 }
fn count(xs: []u8, record: Record) -> i64 {
    return xs.len + record.len
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'example.kova'
            path.write_text(source, encoding='utf-8')
            for mode in ('--check', '--write'):
                with self.subTest(mode=mode):
                    result = self.run_cli(mode, '--paths', path, '--json')
                    self.assertEqual(1, result.returncode, result.stdout + result.stderr)
                    [issue] = json.loads(result.stdout)['files'][0]['issues']
                    self.assertEqual(('len_property', 'review'), (issue['rule'], issue['status']))
                    self.assertIn('slice or array', issue['reason'])
                    self.assertEqual(source, path.read_text(encoding='utf-8'))

    def test_malformed_source_prevents_all_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good, bad = root / 'a.kova', root / 'b.kova'
            good.write_text('xs.len\n')
            bad.write_text('"unterminated\n')
            result = self.run_cli('--write', '--paths', root, '--json')
            self.assertEqual(2, result.returncode)
            self.assertTrue(json.loads(result.stdout)['errors'])
            self.assertEqual('xs.len\n', good.read_text())

    def test_real_std_audit_is_read_only(self):
        root = ROOT / 'std/bytes'
        before = {p: p.read_bytes() for p in root.rglob('*.kova')}
        result = self.run_cli('--report-audit', '--paths', root, '--json')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)['errors'])
        self.assertEqual(before, {p: p.read_bytes() for p in before})


if __name__ == '__main__':
    unittest.main()
