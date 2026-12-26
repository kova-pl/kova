import json
import os
import subprocess
import unittest

from witness import OUTPUT, ROOT, generate


class Model(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.artifact = json.loads(json.dumps(generate()))
        cls.cases = cls.artifact['cases']

    def test_snapshot(self):
        self.assertEqual(self.artifact, json.loads(OUTPUT.read_text(encoding='utf-8')))

    def test_visibility(self):
        expected = {
            'delayed_wakeup': [[1, 3]], 'wake_only': [], 'migration_only': [],
            'worker_migration': [[1, 3], [5, 6]],
            'concurrent_sharing': [[1, 3], [5, 6]],
            'cancel_late_wakeup': [[1, 6], [3, 4], [8, 9]],
            'cancelled_join': [], 'successful_join': [[1, 2]],
            'generation_reuse': [[3, 4]], 'generation_only': [],
            'premature_release': [[2, 4]], 'early_close': [],
            'close_after_publish': [[1, 3]],
        }
        self.assertEqual(expected.keys(), self.cases.keys())
        for name, edges in expected.items():
            with self.subTest(name=name):
                case = self.cases[name]
                self.assertEqual(sorted(case['synchronizes_with']), edges)
                self.assertEqual(case['outcomes'], ['fresh'] if edges else ['fresh', 'stale'])

    def test_shortest_violations(self):
        expected = {
            'wake_only': {'missing_visibility': [1, 2]},
            'migration_only': {'missing_visibility': [1, 2]},
            'cancelled_join': {'missing_visibility': [2, 3, 4]},
            'early_close': {'missing_visibility': [2, 3]},
            'generation_only': {'missing_visibility': [3, 4],
                                'overwrite_while_pinned': [0, 3, 4]},
            'premature_release': {'overwrite_while_pinned': [0, 1, 2, 4, 5, 6]},
            'concurrent_sharing': {'exclusive_owner_retained_access': [0, 1, 2, 3, 4]},
        }
        for name, case in self.cases.items():
            with self.subTest(name=name):
                self.assertEqual(case['shortest_violations'], expected.get(name, {}))


class Hardware(unittest.TestCase):
    def test_pooled_kova_fixture(self):
        fixture = ROOT / 'tests/std_units/mem/cross_manager_transfer_cancel_test.kova'
        subprocess.run([os.environ['KOVA_BIN'], 'test', str(fixture), '--sanitize=mem'],
                       cwd=ROOT, check=True)
