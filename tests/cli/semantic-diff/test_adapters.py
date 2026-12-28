import importlib.util
from pathlib import Path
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


if __name__ == '__main__':
    unittest.main()
