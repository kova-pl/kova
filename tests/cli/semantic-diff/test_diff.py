import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / 'tools/baselines/semantic-diff'
sys.path.insert(0, str(TOOL))
import compare
import run_diff


def observation(**changes):
    fields = dict(key=compare.CaseKey('test', 'aarch64', 'i64', ('ffffffffffffffff',), 'rhs'),
                  consumer='a', status='ok', value_bits='0000000000000000', first_failure=None,
                  reachability={'reached': True}, events=('drop', 'defer'),
                  support={'executed': True}, evidence={})
    fields.update(changes)
    return compare.Observation(**fields)


def classification(*rows, confirmed=True):
    return compare.compare_case({'id': 'test', 'rule_confirmed': confirmed}, list(rows))['classification']


class TestCaseIdentity(unittest.TestCase):
    def test_identity(self):
        a = observation()
        self.assertEqual(classification(a, observation(consumer='b')), 'MATCH')
        for key in (compare.CaseKey('test', 'aarch64', 'i32', ('ffffffff',), 'rhs'),
                    compare.CaseKey('test', 'aarch64', 'i64', ('0000000000000000',), 'rhs'),
                    compare.CaseKey('test', 'aarch64', 'i64', ('ffffffffffffffff',), 'other'),
                    compare.CaseKey('test', 'wasm32', 'i64', ('ffffffffffffffff',), 'rhs')):
            self.assertEqual(classification(a, observation(key=key)), 'INVALID_EVIDENCE')


class TestNumericNormalization(unittest.TestCase):
    def test_float_nan_and_signed_zero(self):
        self.assertFalse(compare.float_bits_equal('0', '0x8000000000000000', 64, 'category'))
        self.assertFalse(compare.float_bits_equal('0x7ff8000000000001', '0x7ff8000000000002', 64))
        self.assertTrue(compare.float_bits_equal('0x7ff8000000000001', '0x7ff8000000000002', 64, 'category'))

    def test_twos_complement_and_bits(self):
        self.assertEqual(compare.normalize_bits('-1', 64), compare.normalize_bits('0xffffffffffffffff', 64))
        self.assertNotEqual(compare.normalize_bits('0', 64), compare.normalize_bits('0x8000000000000000', 64))
        self.assertNotEqual(compare.normalize_bits('0x3ff0000000000000', 64), compare.normalize_bits('0x3ff0000000000001', 64))
        with self.assertRaises(ValueError):
            compare.normalize_bits('256', 8)


class TestProofReachability(unittest.TestCase):
    def test_requires_and_path_bindings(self):
        conditions = [{'name': 'd', 'op': 'ne', 'value': '0'},
                      {'name': 'rhs', 'op': 'eq', 'value': 'entered'}]
        self.assertEqual(compare.check_reachability({'d': '2', 'rhs': 'entered'}, conditions), 'reached')
        self.assertEqual(compare.check_reachability({'d': '0', 'rhs': 'entered'}, conditions), 'unreached')
        self.assertEqual(compare.check_reachability({'d': '2'}, conditions), 'unknown')
        self.assertEqual(compare.check_reachability({'d': '2', 'rhs': 'skipped'}, conditions), 'unreached')
        self.assertEqual(compare.check_reachability({'rhs': 'short_circuit'}, conditions), 'unknown')

    def test_unknown_and_unreached(self):
        a = observation()
        for reach in ({}, {'reached': False}, {'reached': None}):
            self.assertEqual(classification(a, observation(reachability=reach)), 'BACKEND_GAP')
        self.assertEqual(classification(a, observation(status='unknown')), 'BACKEND_GAP')


class TestTraceComparison(unittest.TestCase):
    def test_swapped_deleted_repeated(self):
        expect = ('drop', 'defer', 'unlock')
        self.assertIsNone(compare.first_event_diff(expect, expect))
        self.assertEqual(compare.first_event_diff(expect, ('defer', 'drop', 'unlock'))['index'], 0)
        self.assertEqual(compare.first_event_diff(expect, ('drop', 'unlock'))['index'], 1)
        self.assertEqual(compare.first_event_diff(expect, ('drop', 'defer', 'defer', 'unlock'))['index'], 2)


class TestDifferenceClassification(unittest.TestCase):
    def test_failures_and_capability_gaps(self):
        a = observation()
        for status in ('unknown', 'unsupported', 'skipped_env', 'timeout', 'error'):
            self.assertEqual(classification(a, observation(status=status)), 'BACKEND_GAP')
        self.assertEqual(classification(a, observation(support={'executed': True, 'fallback': True})), 'BACKEND_GAP')
        self.assertEqual(classification(a, observation(value_bits='0000000000000001')), 'IMPLEMENTATION_ERROR')
        self.assertEqual(classification(a, observation(status='trap', first_failure={'kind': 'div_zero'})), 'IMPLEMENTATION_ERROR')
        self.assertEqual(classification(a, observation(value_bits='1'), confirmed=False), 'UNRESOLVED')

    def test_actual_numeric_mode_comparison(self):
        evidence = {'source_sha256': 'a' * 64, 'inputs': {'a': '1'},
                    'target_probe': {'status': 'executed'}}
        def row(backend, value):
            return {'consumer': 'numeric', 'backend': backend, 'width': 'i64',
                    'evidence': copy.deepcopy(evidence),
                    'observed': {'kind': 'value', 'value': value, 'ty': 'i64'}}
        def trap(backend, kind, message):
            return {'consumer': 'numeric', 'backend': backend, 'width': 'i64',
                    'evidence': copy.deepcopy(evidence),
                    'observed': {'kind': 'trap', 'trap_kind': kind, 'trap_message': message}}
        self.assertEqual(run_diff.compare_numeric_modes([row('llvm', '0'), row('llvm-rel', '0')])['status'], 'same_observed_outcome')
        self.assertEqual(run_diff.compare_numeric_modes([row('llvm', '0'), row('llvm-rel', '1')])['status'], 'different_observed_outcome')
        fallback = row('llvm-rel', '0')
        fallback['evidence']['target_probe']['status'] = 'unavailable'
        self.assertEqual(run_diff.compare_numeric_modes([row('llvm', '0'), fallback])['status'], 'gap')
        wrong = row('llvm-rel', '0')
        wrong['evidence']['inputs']['a'] = '2'
        self.assertEqual(run_diff.compare_numeric_modes([row('llvm', '0'), wrong])['status'], 'invalid_evidence')
        shift = trap('llvm', 0, 'shift count out of bounds')
        shift_release = trap('llvm-rel', 0, '  SHIFT   COUNT OUT OF BOUNDS ')
        self.assertEqual(run_diff.compare_numeric_modes([shift, shift_release])['status'], 'same_observed_outcome')
        arithmetic = trap('llvm', 3, 'arithmetic overflow')
        division = trap('llvm-rel', 3, 'signed division overflow')
        self.assertEqual(run_diff.compare_numeric_modes([arithmetic, division])['status'], 'different_observed_outcome')
        missing_message = trap('llvm-rel', 3, None)
        self.assertEqual(run_diff.compare_numeric_modes([arithmetic, missing_message])['status'], 'gap')
        self.assertEqual(run_diff.compare_numeric_modes([trap('llvm', None, 'shift count out of bounds'),
                                                         trap('llvm-rel', None, 'shift count out of bounds')])['status'], 'gap')

    def test_draft_isolated_from_runtime(self):
        case = {'id': 'i64.min_rem_neg_one'}
        proof = {'consumer': 'g1', 'goals': [{'status': 'failed', 'counterexample': [
            {'name': 'a', 'value': '-9223372036854775808'}, {'name': 'd', 'value': '-1'}]}]}
        self.assertEqual(run_diff.classify(case, [proof])['classification'], 'DRAFT_DIFFERENCE')
        self.assertEqual(run_diff.classify(case, [])['classification'], 'BACKEND_GAP')
        proof['goals'][0]['counterexample'].pop()
        self.assertEqual(run_diff.classify(case, [proof])['classification'], 'UNRESOLVED')


class TestOfflineReportValidation(unittest.TestCase):
    def report(self):
        report = {'schema_version': 1,
                  'provenance': {'commit': 'a', 'compiler': {'path': 'kova', 'sha256': 'a' * 64},
                                 'inputs': {'tests/cli/semantic-diff/cases-v1.json': 'a' * 64,
                                            'tests/cli/semantic-diff/schema-v1.json': 'a' * 64},
                                 'argv': ['run_diff.py']},
                  'cases': [{'id': 'case', 'sources': ['source']}],
                  'observations': [{'case_id': 'case'}], 'differences': [], 'gaps': [],
                  'summary': {'cases': 1, 'observations': 1, 'gaps': 0}, 'replay': {}}
        report['replay']['sha256'] = run_diff.digest(report)
        return report

    def test_offline_replay(self):
        with tempfile.TemporaryDirectory(prefix='semantic-offline-') as tmp:
            directory = Path(tmp)
            (directory / 'semantic-diff.v1.json').write_text(json.dumps(self.report()))
            result = subprocess.run([sys.executable, '-B', str(TOOL / 'run_diff.py'),
                                     '--input-dir', str(directory), '--validate-only'],
                                    cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_corrupt_and_duplicate_rejected(self):
        report = self.report()
        report['cases'].append(report['cases'][0])
        report['replay']['sha256'] = run_diff.digest(report)
        with self.assertRaises(ValueError):
            run_diff.validate(report)
        report = self.report()
        report['provenance']['compiler'].pop('sha256')
        report['replay']['sha256'] = run_diff.digest(report)
        with self.assertRaises(ValueError):
            run_diff.validate(report)
        report = self.report()
        report['provenance']['inputs'] = {}
        report['replay']['sha256'] = run_diff.digest(report)
        with self.assertRaises(ValueError):
            run_diff.validate(report)
        report = self.report()
        report['summary']['cases'] = 999
        report['replay']['sha256'] = run_diff.digest(report)
        with self.assertRaises(ValueError):
            run_diff.validate(report)
        with tempfile.TemporaryDirectory(prefix='semantic-broken-') as tmp:
            directory = Path(tmp)
            (directory / 'semantic-diff.v1.json').write_text('{')
            result = subprocess.run([sys.executable, '-B', str(TOOL / 'run_diff.py'), '--input-dir',
                                     str(directory), '--validate-only'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)


class TestLiveReportCollection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='semantic-diff-test-')
        cls.output = Path(cls.tmp.name)
        cls.kova = os.environ.get('KOVA_BIN')
        if not cls.kova:
            raise unittest.SkipTest('KOVA_BIN not set: live collection unavailable')
        cls.command = [sys.executable, '-B', str(TOOL / 'run_diff.py'), '--kova', cls.kova,
                       '--case', 'i64.min_rem_neg_one', '--output-dir', str(cls.output)]
        proc = subprocess.run(cls.command, cwd=ROOT, capture_output=True, text=True, timeout=240)
        if proc.returncode:
            raise AssertionError(f'collection failed: {proc.returncode} {proc.stdout} {proc.stderr}')
        cls.report = json.loads((cls.output / 'semantic-diff.v1.json').read_text())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_four_way_isolation_and_live_replay(self):
        observations = self.report['observations']
        consumers = {r['consumer'] for r in observations}
        self.assertTrue({'g1', 'numeric', 'e1.reference_oracle', 'e1.z3_qfbv_wdvc', 'e1.smir_tlc',
                         'shared.comptime', 'shared.runtime', 'shared.g1'} <= consumers)
        shared = [r for r in observations if r['consumer'].startswith('shared.')]
        self.assertEqual(len({r['source_sha256'] for r in shared}), 1)
        self.assertEqual({r['mode'] for r in shared if 'mode' in r}, {'Debug', 'Release'})
        self.assertTrue(any(r.get('backend') == 'llvm' for r in observations))


class TestCaseSelection(unittest.TestCase):
    def test_dynamic_ids_selectable_without_collection(self):
        with tempfile.TemporaryDirectory(prefix='semantic-selection-') as tmp:
            root = Path(tmp)
            (root / 'tests/cli/semantic-diff').mkdir(parents=True)
            (root / 'tests/cli/fixed-width-numeric-trap-matrix').mkdir(parents=True)
            (root / 'tools/fv_verify').mkdir(parents=True)
            (root / 'tests/cli/semantic-diff/cases-v1.json').write_text(json.dumps({
                'schema_version': 1,
                'cases': [{'id': 'mapped', 'sources': ['numeric:kept']}]}))
            (root / 'tests/cli/fixed-width-numeric-trap-matrix/oracle-v1.json').write_text(json.dumps({
                'cases': [{'id': 'i64_max_add_one_trap'}]}))
            (root / 'tools/fv_verify/e1_four_way_parity.py').write_text(
                'class Row:\n    case_id = "wd_i64_div_by_zero"\n'
                'def build_e1_corpus():\n    return [Row()]\n')
            output = root / 'out'
            seen = {}
            def fake_collect(repo, kova, z3, cases, argv):
                seen['cases'] = cases
                return {'schema_version': 1, 'provenance': {}, 'cases': cases,
                        'observations': [{'case_id': cases[0]['id']}],
                        'differences': [], 'gaps': [], 'summary': {},
                        'replay': {}}
            with mock.patch.object(run_diff, 'collect', side_effect=fake_collect), \
                 mock.patch.object(run_diff, 'validate', return_value=None):
                rc = run_diff.main(['--repo-root', str(root), '--kova', sys.executable,
                                    '--case', 'numeric.i64_max_add_one_trap',
                                    '--output-dir', str(output)])
        self.assertEqual(rc, 0)
        self.assertEqual(seen['cases'], [{'id': 'numeric.i64_max_add_one_trap',
                                          'sources': ['numeric:i64_max_add_one_trap']}])


class TestMalformedReport(unittest.TestCase):
    def report(self):
        return TestOfflineReportValidation.report(self)

    def test_null_and_scalar_entries_rejected(self):
        for key in ('observations', 'differences', 'gaps'):
            for value in (None, 1, 'scalar', []):
                report = self.report()
                report[key] = [value]
                with self.assertRaisesRegex(ValueError, f'invalid {key} entry'):
                    run_diff.validate(report)

    def test_cli_returns_2_for_malformed_entry(self):
        with tempfile.TemporaryDirectory(prefix='semantic-malformed-') as tmp:
            directory = Path(tmp)
            report = self.report()
            report['observations'] = [None]
            report['replay']['sha256'] = run_diff.digest(report)
            (directory / 'semantic-diff.v1.json').write_text(json.dumps(report))
            result = subprocess.run([sys.executable, '-B', str(TOOL / 'run_diff.py'),
                                     '--input-dir', str(directory), '--validate-only'],
                                    cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn('Traceback', result.stderr)


class TestCTestRegistration(unittest.TestCase):
    def test_live_compiler_and_timeout_are_registered(self):
        text = (ROOT / 'cmake/KovaTestRegistration.cmake').read_text(encoding='utf-8')
        start = text.index('add_test(NAME kova_kov1916_semantic_diff')
        end = text.index('\nadd_test(', start + 1)
        block = text[start:end]
        self.assertIn('KOVA_BIN=${_keel_public_exe}', block)
        self.assertIn('TIMEOUT 300', block)
        self.assertNotIn('TIMEOUT 60', block)


if __name__ == '__main__':
    unittest.main()
