"""Run the bounded KOV-1908 model and check its downstream witness contract."""
import json
import os
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests/verify/kov1908_dual_manager.kova'
WITNESS = ROOT / 'tests/verify/kov1908_dual_manager.witness.json'


class DualManagerWitnessTest(unittest.TestCase):
    def test_executable_protocol(self):
        env = os.environ.copy()
        env['KOVA_SOURCE_ROOT'] = str(ROOT)
        env['KOVA_STD_DIR'] = str(ROOT / 'std')
        executable = env.get('KOVA_BIN', 'kova')
        result = subprocess.run([executable, 'run', '--sanitize=mem', str(FIXTURE)],
                                cwd=ROOT, env=env, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('storage/adopted x reusable/exhausted: PASS', result.stdout)

    def test_handoff_orders_and_nonquiescence(self):
        witness = json.loads(WITNESS.read_text(encoding='utf-8'))
        self.assertEqual(witness['schema'], 'kova.dual-manager-witness.v1')
        self.assertFalse(witness['fully_verified'])
        self.assertEqual(set(witness['downstream']), {'KOV-2007', 'KOV-2114', 'KOV-2127', 'KOV-2135'})
        self.assertEqual(set(witness['relations']), {'ownership', 'access', 'wait'})
        self.assertEqual(set(witness['preconditions']), {'public_call', 'internal_keepalive', 'cross_domain'})
        self.assertTrue(witness['manual_guarantees'])
        events = witness['events']
        self.assertEqual([e['id'] for e in events], ['lease', 'callback_enter', 'close', 'early_reclaim',
                         'callback_exit', 'release_lease', 'a_exit', 'reclaim', 'late_completion'])
        self.assertFalse(events[2]['accepting'])
        self.assertTrue(events[2]['a_active'])
        self.assertTrue(events[2]['callback_active'])
        self.assertEqual((events[3]['drops'], events[3]['frees']), (0, 0))
        self.assertEqual(len(witness['shortest_known_cycle']), 2)
        self.assertEqual(len(witness['shortest_known_reentry']), 4)

    def test_cleanup_matrix(self):
        witness = json.loads(WITNESS.read_text(encoding='utf-8'))
        actual = {(r['ownership'], r['generation']): (r['manager_payload_drops'], r['control_frees'], r['storage_reuses'])
                  for r in witness['counts']}
        self.assertEqual(len(witness['counts']), 4)
        self.assertEqual(actual, {('storage-only', 'available'): (0, 1, 1),
                                  ('adopted', 'available'): (1, 1, 1),
                                  ('storage-only', 'exhausted'): (0, 1, 0),
                                  ('adopted', 'exhausted'): (1, 1, 0)})


if __name__ == '__main__':
    unittest.main()
