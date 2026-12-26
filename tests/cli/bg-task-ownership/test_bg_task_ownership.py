import json
from pathlib import Path
import subprocess
import sys
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PACKAGE = ROOT / 'tools/baselines/bg-task-ownership'


class BackgroundTaskOwnership(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = subprocess.run([sys.executable, '-B', str(PACKAGE / 'run.py')],
                                    cwd=ROOT, capture_output=True, text=True, check=False)
        cls.report = json.loads(cls.result.stdout)

    def test_envelope(self):
        schema = json.loads((PACKAGE / 'schema-v1.json').read_text())
        self.assertEqual(set(self.report), set(schema['required']))
        self.assertEqual(self.report['schema_version'], 1)
        self.assertEqual(self.report['artifact_id'], 'bg-task-ownership')
        head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True)
        self.assertEqual(self.report['commit'], head.strip())
        self.assertEqual(self.report['targets_checked'],
                         ['Scheduler', 'Scope', 'Supervisor', 'Task', 'TaskManager'])
        self.assertIsInstance(self.report['uncovered_items'], list)

    def test_matrix(self):
        expected = json.loads((HERE / 'expected-matrix.json').read_text())
        records = self.report['records']
        self.assertCountEqual([record['path'] for record in records], expected.keys())
        fields = ('target', 'failure_receiver', 'cleanup_owner', 'final_owner', 'evidence')
        for record in records:
            with self.subTest(path=record['path']):
                self.assertEqual([record[field] for field in fields], expected[record['path']])
                self.assertIs(record['passed'], True, self.result.stderr)
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
