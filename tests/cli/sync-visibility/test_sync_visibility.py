import copy
import json
from pathlib import Path
import re
import runpy
import unittest


HERE = Path(__file__).resolve().parent
BASELINE = HERE.parents[2] / 'tools/baselines/sync-visibility'
RUNNER = runpy.run_path(str(BASELINE / 'run.py'))
MATRIX = json.loads((HERE / 'expected-outcomes.json').read_text(encoding='utf-8'))
CASES = {case['name']: case for case in MATRIX['cases']}


class SyncVisibilityTests(unittest.TestCase):
    def test_matrix(self):
        self.assertEqual(RUNNER['check'](MATRIX), len(CASES))

    def test_schema_event_vocabulary(self):
        schema = json.loads((BASELINE / 'schema-v1.json').read_text(encoding='utf-8'))
        fields = schema['properties']['cases']['items']['properties']
        pattern = fields['events']['items']['pattern']
        for case in CASES.values():
            for event in case['events']:
                self.assertIsNotNone(re.fullmatch(pattern, event), event)

    def test_primitive_controls(self):
        for positive, negative in [
            ('spawn-before', 'spawn-after'), ('join-success', 'join-cancelled'),
            ('mutex-handoff', 'mutex-other'), ('rw-reader', 'rw-other'),
            ('channel-match', 'channel-other'), ('freeze-published', 'freeze-alone'),
            ('migration-local', 'migration-unrelated'),
        ]:
            with self.subTest(primitive=positive):
                self.assertEqual(CASES[positive]['forbidden'], ['stale'])
                self.assertCountEqual(CASES[negative]['allowed'], ['fresh', 'stale'])

    def test_failure_and_cancellation_never_synchronize(self):
        for name in ['try-lock-failed', 'try-send-failed', 'try-recv-failed',
                     'join-cancelled', 'send-cancelled', 'recv-cancelled',
                     'lock-cancelled', 'cancel-request', 'queue-length', 'close-reuse']:
            with self.subTest(case=name):
                edges, outcomes = RUNNER['model'](CASES[name]['events'])
                self.assertEqual(edges, [])
                self.assertEqual(outcomes, {'fresh', 'stale'})

    def test_rejects_incorrect_expectations_on_every_row(self):
        for index, case in enumerate(MATRIX['cases']):
            for field in ('sync', 'allowed', 'forbidden'):
                with self.subTest(case=case['name'], field=field):
                    altered = copy.deepcopy(MATRIX)
                    row = altered['cases'][index]
                    row[field] = [] if row[field] else ([[0, 1]] if field == 'sync' else ['fresh'])
                    with self.assertRaisesRegex(ValueError, case['name']):
                        RUNNER['check'](altered)


if __name__ == '__main__':
    unittest.main()
