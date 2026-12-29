import importlib.util
from pathlib import Path
import sys
import unittest

PATH = Path(__file__).resolve().parents[3] / 'tools/baselines/semantic-diff/compare.py'
spec = importlib.util.spec_from_file_location('semantic_compare', PATH)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class ComparisonTests(unittest.TestCase):
    def observation(self, **changes):
        values = dict(key=module.CaseKey('a', 'host', 'i64', ('ffffffffffffffff',), 'p'),
                      consumer='one', status='ok', value_bits='0', first_failure=None,
                      reachability={'reached': True}, events=('drop', 'defer'),
                      support={'executed': True}, evidence={})
        values.update(changes)
        return module.Observation(**values)

    def test_bits(self):
        self.assertEqual(module.normalize_bits('-1', 64), 'ffffffffffffffff')
        self.assertNotEqual(module.normalize_bits('0', 64), module.normalize_bits('0x8000000000000000', 64))
        with self.assertRaises(ValueError):
            module.normalize_bits('256', 8)

    def test_first_event(self):
        self.assertEqual(module.first_event_diff(('a', 'b'), ('b', 'a'))['index'], 0)
        self.assertEqual(module.first_event_diff(('a',), ('a', 'a'))['index'], 1)
        self.assertEqual(module.first_event_diff(('a', 'b'), ('a',))['index'], 1)

    def test_scope_and_support(self):
        a = self.observation()
        case = {'id': 'a', 'rule_confirmed': True}
        self.assertEqual(module.compare_case(case, [a, self.observation(consumer='two')])['classification'], 'MATCH')
        self.assertEqual(module.compare_case(case, [a, self.observation(status='unknown')])['classification'], 'BACKEND_GAP')
        self.assertEqual(module.compare_case(case, [a, self.observation(support={'executed': True, 'fallback': True})])['classification'], 'BACKEND_GAP')
        self.assertEqual(module.compare_case(case, [a, self.observation(reachability={'reached': False})])['classification'], 'BACKEND_GAP')
        self.assertEqual(module.compare_case(case, [a, self.observation(value_bits='1')])['classification'], 'IMPLEMENTATION_ERROR')
        for key in (module.CaseKey('a', 'host', 'i32', ('ffffffff',), 'p'),
                    module.CaseKey('a', 'host', 'i64', ('0',), 'p'),
                    module.CaseKey('a', 'host', 'i64', ('ffffffffffffffff',), 'q')):
            self.assertEqual(module.compare_case(case, [a, self.observation(key=key)])['classification'], 'INVALID_EVIDENCE')

    def test_duplicate(self):
        self.assertTrue(module.validate_cases({'cases': [{'id': 'x', 'sources': ['a']}, {'id': 'x', 'sources': ['b'] }]}))


if __name__ == '__main__':
    unittest.main()
