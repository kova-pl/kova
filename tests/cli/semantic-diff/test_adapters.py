import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

PATH = Path(__file__).resolve().parents[3] / 'tools/baselines/semantic-diff/adapters.py'
spec = importlib.util.spec_from_file_location('semantic_adapters', PATH)
adapters = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapters)


class VerifyAdapterTests(unittest.TestCase):
    def payload(self):
        return {'schema': 'kova.verify.v1', 'scope': {'fn_filter': 'f'}, 'results': [
            {'function': 'f', 'goal': 'ensures', 'kind': 'ensures', 'status': 'proved',
             'file': 'a.kova', 'line': 3, 'col': 1},
            {'function': 'f', 'goal': 'rem_by_zero', 'kind': 'safety', 'status': 'failed',
             'file': 'a.kova', 'line': 4, 'col': 9,
             'counterexample': [{'name': 'a', 'value': '-9223372036854775808'},
                                {'name': 'd', 'value': '-1'}]}]}

    def test_all_goals_and_unconfirmed_reachability(self):
        rows = adapters.parse_verify_result('f', self.payload(), 10)
        self.assertEqual([r['status'] for r in rows], ['proved', 'failed'])
        self.assertEqual(rows[1]['counterexample'][1]['value'], '-1')
        self.assertTrue(all(r['reachability'] == 'unconfirmed' for r in rows))

    def test_scope_and_schema_rejected(self):
        with self.assertRaises(ValueError):
            adapters.parse_verify_result('other', self.payload(), 10)
        with self.assertRaises(ValueError):
            adapters.parse_verify_result('f', {'schema': 'wrong'}, 10)


class TraceAdapterTests(unittest.TestCase):
    def result(self, exit_code, stdout='', stderr='', timeout=False):
        return {'argv': ['fixture'], 'exit_code': exit_code, 'stdout': stdout,
                'stderr': stderr, 'timeout': timeout}

    def test_fixture_specific_execution_contract(self):
        self.assertEqual(adapters.classify_trace_result('runtime', self.result(0, 'event\n')),
                         ('executed', None))
        self.assertEqual(adapters.classify_trace_result('runtime', self.result(-11)),
                         ('unexpected_exit', 'fixture exited -11'))
        self.assertEqual(adapters.classify_trace_result('trap', self.result(0)),
                         ('unexpected_success', 'isolated trap fixture exited successfully'))
        self.assertEqual(adapters.classify_trace_result('trap', self.result(101, stderr='unrelated failure')),
                         ('unexpected_outcome', 'isolated trap diagnostic was not observed'))
        self.assertEqual(adapters.classify_trace_result(
            'trap', self.result(101, stderr='KOV1894 isolated trap\n')), ('executed', None))
        self.assertEqual(adapters.classify_trace_result('runtime', self.result(None, timeout=True)),
                         ('timeout', 'fixture execution timed out'))

    def test_collect_marks_failed_execution_as_gap(self):
        with tempfile.TemporaryDirectory(prefix='semantic-trace-test-') as tmp:
            root = Path(tmp)
            fixture_dir = root / 'tests/cli/eval-order-trace'
            fixture_dir.mkdir(parents=True)
            (fixture_dir / 'runtime.kova').write_text('package runtime\n', encoding='utf-8')
            original = adapters.run
            def fake_run(argv, cwd, env, timeout=90):
                if 'build' in argv:
                    return self.result(0)
                return self.result(-6)
            adapters.run = fake_run
            try:
                rows = adapters.collect_trace(root, root / 'kova', {}, [
                    {'id': 'cleanup.runtime', 'sources': ['trace:runtime']}])
            finally:
                adapters.run = original
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(r['status'] == 'unexpected_exit' for r in rows))
            self.assertTrue(all(r['raw']['exit_code'] == -6 for r in rows))


class E1AdapterTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(__file__).resolve().parents[3] / 'tools/fv_verify/e1_four_way_parity.py'
        self.e1 = adapters.load_module('semantic_e1_test_' + self.id(), self.path)

    def test_selected_case_ids_filter_corpus(self):
        cases = self.e1.build_e1_corpus()
        selected = next(c for c in cases if c.case_id == 'wd_i64_div_by_zero')
        self.assertEqual(self.e1.select_e1_cases(cases, (selected.case_id,)), [selected])
        self.assertEqual(len(self.e1.select_e1_cases(cases, None)), len(cases))

    def test_unknown_case_ids_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unknown E1 case ids'):
            self.e1.select_e1_cases(self.e1.build_e1_corpus(), ('missing',))

    def test_adapter_scopes_runner_to_selected_cases(self):
        cases = [{'id': 'i64.div_zero', 'sources': ['e1:wd_i64_div_by_zero']}]
        suite = {'results': [{'case_id': 'wd_i64_div_by_zero',
                              'smir_digest': 'digest',
                              'oracle': {'status': 'ok'},
                              'comptime_vm': {'status': 'ok'},
                              'native_runtime': {'status': 'ok'},
                              'z3_qfbv_wdvc': {'status': 'ok'},
                              'smir_tlc': {'status': 'skipped_env'}}]}
        with (mock.patch.object(adapters, 'load_module', return_value=self.e1),
              mock.patch.object(self.e1, 'run_e1_parity_suite', return_value=suite) as runner):
            adapters.collect_e1(Path.cwd(), Path('kova'), 'z3', cases)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.kwargs['case_ids'], ('wd_i64_div_by_zero',))


class SharedAdapterTests(unittest.TestCase):
    def test_solver_unavailable_proof_retains_fixture_hash(self):
        with tempfile.TemporaryDirectory(prefix='semantic-shared-test-') as tmp:
            root = Path(tmp)
            fixture = root / 'tests/cli/semantic-diff/fixtures/arithmetic.kova'
            fixture.parent.mkdir(parents=True)
            fixture.write_text('package fixture\n', encoding='utf-8')
            original = adapters.run
            def fake_run(argv, cwd, env, timeout=90):
                return {'argv': [str(x) for x in argv], 'exit_code': 0,
                        'stdout': '', 'stderr': '', 'timeout': False}
            adapters.run = fake_run
            try:
                rows = adapters.collect_shared_rem(
                    root, root / 'kova', None, {},
                    [{'id': 'i64.min_rem_neg_one', 'sources': []}])
            finally:
                adapters.run = original
            proof = next(row for row in rows if row['consumer'] == 'shared.g1')
            self.assertEqual(proof['status'], 'skipped_env')
            self.assertEqual(proof['source_sha256'], adapters.sha(fixture))
            for row in rows:
                self.assertIn('source_sha256', row)


if __name__ == '__main__':
    unittest.main()
