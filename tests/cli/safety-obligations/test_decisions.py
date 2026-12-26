import json
import os
from pathlib import Path
import subprocess
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TABLE = json.loads((ROOT / 'tools/baselines/safety-obligations/decision_table.json').read_text())
FIXTURE = json.loads((HERE / 'cases.json').read_text())
CASES = [dict(zip(FIXTURE['columns'], row, strict=True)) for row in FIXTURE['cases']]


def decide(case):
    status = case['status']
    trusted = case['producer'] == 'rechecked'
    conditions = {
        'core_rejected': case['core_rejected'],
        'counterexample': trusted and status == 'failed',
        'forged': not trusted and status == 'proved',
        'timeout': status == 'timeout' or case['goals_timeout'] != 0,
        'proved': trusted and status == 'proved' and 0 < case['targets'] == case['covered'],
        'unproved': True,
    }
    index = next(index for index, reason in enumerate(TABLE['precedence']) if conditions[reason])
    decision = TABLE[case['tier']][case['policy']][index]
    if decision == 'require_guard':
        decision = TABLE['require_guard'][case['guard']]
    return status.upper(), decision


class SafetyObligations(unittest.TestCase):
    def test_decisions(self):
        self.assertEqual(len(CASES), len({case['id'] for case in CASES}))
        self.assertEqual(set(TABLE['status_exit']), {case['verdict'] for case in CASES})
        for case in CASES:
            with self.subTest(case=case['id']):
                self.assertEqual(decide(case), (case['verdict'], case['decision']))

    def test_mandatory_fail_closed(self):
        for policy in ('ordinary', 'proof_required'):
            for guard in ('present', 'missing'):
                base = dict(CASES[0], policy=policy, guard=guard)
                for override in ({'status': 'timeout'}, {'goals_timeout': 1}, {'producer': 'plugin'}):
                    with self.subTest(policy=policy, guard=guard, override=override):
                        self.assertEqual(decide(base | override)[1], 'reject')

    @unittest.skipUnless(os.getenv('KOVA_BIN'), 'set KOVA_BIN for live receipt check')
    def test_empty_scope_receipt(self):
        result = subprocess.run(
            [os.environ['KOVA_BIN'], 'verify', '--json', '--emit-only', '--filter',
             'no_such_target_*', 'tests/verify/proved_kernels.kova'],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        receipt = json.loads(result.stdout)
        self.assertEqual(result.returncode, TABLE['status_exit']['NO_GOALS'], result.stderr)
        self.assertEqual(receipt['status'], 'no_goals')
        self.assertEqual(receipt['verdict'], 'NO_GOALS')
        self.assertEqual(receipt['scope']['target_functions'], [])
