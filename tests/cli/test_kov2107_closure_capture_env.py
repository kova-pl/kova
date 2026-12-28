"""KOV-2107 delta baseline: closure capture authorization and environment
responsibility split between current main and the ticket target.

Only the delta over KOV-1896 (closure capture/escape) is probed here; the
legacy matrix and fixtures are reused, not duplicated. Every probe in
`tools/baselines/closure-capture-env/matrix.json` records its source, the
observed behavior on `0a3345a8f`, the target expectation, and the reason.
"""

import json
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/cli/closure-capture-env'
BASELINE = ROOT / 'tools/baselines/closure-capture-env/matrix.json'
COMPILER = Path(os.environ.get(
    'KOVA_BIN', r'C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe'))
SDK_BIN = Path(os.environ.get(
    'KEEL_LLVM_SDK_BIN', r'C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin'))


def environment():
    env = dict(os.environ)
    env['KOVA_SOURCE_ROOT'] = str(ROOT)
    env['KOVA_STD_DIR'] = str(ROOT / 'std')
    env['PATH'] = str(SDK_BIN) + os.sep + env.get('PATH', '')
    return env


def invoke(*args):
    return subprocess.run([str(COMPILER), *map(str, args)], cwd=ROOT, env=environment(),
                          capture_output=True, encoding='utf-8', errors='replace',
                          timeout=120)


def project_diagnostics(raw):
    return [{'code': d['code'], 'severity': d['severity'], 'message': d['message'],
             'line': d.get('line')} for d in raw]


def check(name):
    result = invoke('check', FIXTURES / f'{name}.kova', '--format=json')
    if not result.stdout:
        return result.returncode, [], result.stderr
    diagnostics = project_diagnostics(
        json.loads(result.stdout)['targets'][0]['diagnostics'])
    return result.returncode, diagnostics, result.stderr


def run(name):
    result = invoke('run', FIXTURES / f'{name}.kova')
    code = result.returncode
    if code > 0x7FFFFFFF:
        code -= 0x100000000
    return code, result.stdout.splitlines(), result.stderr


class CaptureEnvironmentBaseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        document = json.loads(BASELINE.read_text(encoding='utf8'))
        cls.document = document
        cls.cases = {case['id']: case for case in document['cases']}
        cls.observations = {}
        for case_id in cls.cases:
            rc, diagnostics, stderr = check(case_id)
            cls.observations[case_id] = {
                'check_exit': rc, 'diagnostics': diagnostics, 'stderr': stderr}
            if rc == 0 and case_id in ('readonly_move',
                                       'retained_callback', 'retained_callback_plain',
                                       'legacy_bind_fn_ident', 'user_bind_shadow_call',
                                       'user_bind_fn_value'):
                exit_code, stdout, _ = run(case_id)
                cls.observations[case_id].update(run_exit=exit_code, stdout=stdout)

    def assert_current(self, case_id):
        """The frozen current block must match this build byte for byte."""
        for key, value in self.cases[case_id]['current_observed'].items():
            self.assertEqual(self.observations[case_id].get(key), value,
                             (case_id, key, self.observations[case_id]))

    def test_case_inventory_is_complete(self):
        required = (
            'implicit_mut', 'write_after_borrow', 'readonly_move',
            'unexecuted_once', 'retained_callback', 'retained_callback_plain',
            'legacy_bind_fn_ident', 'user_bind_shadow_call', 'user_bind_fn_value',
            'legacy_bind_construct',
        )
        self.assertTrue(set(required) <= set(self.cases), sorted(self.cases))
        self.assertEqual({case['verdict'] for case in self.cases.values()},
                         {'MATCH', 'DIFF'})

    def test_capture_authorization_supersedes_historical_observations(self):
        for name, code, line in (('implicit_mut', 'E0961', 9),
                                 ('write_after_borrow', 'E0944', 10)):
            with self.subTest(case=name):
                observed = self.observations[name]
                self.assertNotEqual(observed['check_exit'], 0, observed)
                errors = [(d['code'], d['line']) for d in observed['diagnostics']
                          if d['severity'] == 'error']
                self.assertEqual(errors, [(code, line)], observed)

    def test_read_only_move_closure_is_reusable(self):
        self.assert_current('readonly_move')
        self.assertEqual(self.observations['readonly_move']['stdout'],
                         ['read 71', 'read 71'])

    def test_unexecuted_once_closure_is_rejected(self):
        self.assert_current('unexecuted_once')
        codes = {item['code'] for item in self.observations['unexecuted_once']['diagnostics']}
        self.assertIn('E0942', codes,
                      'unexecuted once closure must be rejected (ticket names E0709)')
        self.assertEqual(self.cases['unexecuted_once']['target']['code'], 'E0709')

    def test_retained_callbacks(self):
        self.assert_current('retained_callback')
        self.assert_current('retained_callback_plain')
        self.assertEqual(self.observations['retained_callback']['stdout'], ['read 71'])
        self.assertEqual(self.observations['retained_callback_plain']['stdout'],
                         ['stored', 'stored'])

    def test_bind_is_legal_as_function_and_value(self):
        self.assert_current('legacy_bind_fn_ident')
        self.assertEqual(self.observations['legacy_bind_fn_ident']['stdout'], ['42'])
        for name in ('user_bind_shadow_call', 'user_bind_fn_value'):
            rc, diagnostics, stderr = check(name)
            self.assertEqual(rc, 0, (name, diagnostics, stderr))
            self.assertEqual(diagnostics, [], name)

    def test_bind_shadow_call_is_a_recorded_open_boundary(self):
        for name in ('user_bind_shadow_call', 'user_bind_fn_value'):
            self.assert_current(name)
            observed = self.observations[name]
            self.assertEqual(observed['run_exit'], -1073741819, (name, observed))
            self.assertEqual(observed['stdout'], [], (name, observed))
            self.assertEqual(self.cases[name]['verdict'], 'DIFF', name)
            print(f'OPEN BOUNDARY KOV-2107: {name} run exit {observed["run_exit"]}')

    def test_legacy_bind_construction_is_retired(self):
        self.assert_current('legacy_bind_construct')
        diagnostic = self.observations['legacy_bind_construct']['diagnostics'][0]
        self.assertEqual(diagnostic['code'], 'E0200')
        self.assertIn('unresolved identifier `bind`', diagnostic['message'])
        self.assertNotEqual(self.cases['legacy_bind_construct']['target']['code'],
                            diagnostic['code'])


class ZeroNewPublicBind(unittest.TestCase):
    """Syntax/parser, prelude, public export and query surfaces."""

    @classmethod
    def setUpClass(cls):
        cls.document = json.loads(BASELINE.read_text(encoding='utf8'))
        cls.surfaces = cls.document['surfaces']
        cls.parser = (ROOT / 'compiler/kova_syntax_arena.kova').read_text(encoding='utf8')
        cls.completions = (ROOT / 'compiler/driver_lsp_query_nav.kova').read_text(encoding='utf8')
        cls.prelude = (ROOT / 'compiler/kova_hir_model.kova').read_text(encoding='utf8')
        cls.build_script = (ROOT / 'compiler/build_script.kova').read_text(encoding='utf8')

    def test_all_surfaces_report_no_new_public_bind(self):
        for name, surface in self.surfaces.items():
            self.assertIs(surface['new_public_bind'], False, name)
            self.assertTrue(surface['source'] and surface['finding'], name)

    def test_keyword_table_has_no_bind_keyword(self):
        self.assertIn('at_kw', self.parser)
        self.assertIn('TOK_IDENT', self.parser)
        self.assertNotIn('"bind"', self.parser)
        self.assertNotIn("'bind'", self.parser)

    def test_completion_table_has_no_bind(self):
        marker = 'let keywords: [54]String = ['
        self.assertIn(marker, self.completions)
        body = self.completions.split(marker, 1)[1].split(']', 1)[0]
        self.assertNotIn('"bind"', body)
        self.assertNotIn("'bind'", body)

    def test_prelude_has_no_bind_declaration(self):
        self.assertNotIn('std.prelude.bind', self.prelude)
        for spelling in ('pub fn bind', 'pub struct Bind', 'pub enum Bind',
                         'pub trait Bind'):
            self.assertNotIn(spelling, self.prelude)

    def test_parser_migration_only_retires_bind_construction(self):
        self.assertIn('`bind` construction is retired', self.build_script)
        self.assertNotIn('pub fn bind', self.build_script)
        self.assertNotIn('pub struct Bind', self.build_script)

    def test_query_surface_has_no_new_bind_symbol(self):
        query = invoke('query', 'bind', '--layer=all', '--json', '--schema=3')
        self.assertEqual(query.returncode, 0, query.stderr)
        payload = json.loads(query.stdout)
        self.assertEqual(payload['query'], 'bind')
        for result in payload['results']:
            self.assertNotIn(
                result['symbol'],
                ('bind', 'std.prelude.bind', 'std.prelude.Bind', 'FunctionObject', 'Bind'),
                result,
            )
            if 'bind' in result['symbol']:
                self.assertNotEqual(result['kind'], 'keyword', result)


if __name__ == '__main__':
    unittest.main()
