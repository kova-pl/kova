import importlib.util
from pathlib import Path
import tempfile
import unittest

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


if __name__ == '__main__':
    unittest.main()
