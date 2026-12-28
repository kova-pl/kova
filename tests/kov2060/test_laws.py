"""Exercise evidence boundaries and execute the emitted commands unchanged."""
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

import laws
from probe import HERE, Observation


class LawTests(unittest.TestCase):
    def test_negative_controls(self):
        # Mutate observations to exercise laws with no broken Kova fixture.
        aa = Observation(True, 0, 0, True)
        ab = Observation(False, -1, -1, False)
        ba = Observation(False, 1, 1, False)
        cases = {
            'Eq.reflexivity': (aa._replace(eq=False),),
            'PartialOrd.reversal': (aa, ab),
            'PartialOrd.transitivity': (ba, ab, ba, ab),
            'PartialOrd.agreement': (ab._replace(partial=0), ba),
            'Ord.totality': (ab._replace(partial=2), ba),
            'Ord.antisymmetry': (ab, ab),
        }
        for law, args in cases.items():
            with self.subTest(law=law):
                self.assertFalse(laws.LAWS[law][1](*args))

    def test_reversal_incomparability(self):
        self.assertTrue(laws.reversal(2, 2))
        self.assertFalse(laws.reversal(1, 2))
        self.assertFalse(laws.reversal(2, -1))

    def test_timeout_is_inconclusive(self):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['laws.py', 'kova']), \
                patch.object(laws, 'collect', side_effect=subprocess.TimeoutExpired('kova', 1)), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(laws.main(), 1)
        self.assertEqual({json.loads(line)['evidence'] for line in output.getvalue().splitlines()},
                         {'timeout', 'unsupported'})

    def test_replay_overrides(self):
        overrides = {'KOVA_RT_LIB': '/a b/rt.a', 'KOVA_BACKEND_RSP': "/a'b/backend.rsp",
                     'KOVA_SOURCE_ROOT': '/source', 'KOVA_STD_DIR': '/std'}
        with patch.dict(os.environ, overrides, clear=True):
            args = shlex.split(laws.replay_command('kova', 1, 'Near', 'PartialEq.symmetry', (0, 1)))
        self.assertEqual(args[0], 'env')
        self.assertCountEqual(args[1:5], [f'{k}={v}' for k, v in overrides.items()])

    def test_replay(self):
        command = [sys.executable, '-B', HERE / 'laws.py', os.environ['KOVA_BIN']]
        output = subprocess.check_output(command, text=True)
        self.assertEqual(output, subprocess.check_output(command, text=True))
        rows = [json.loads(line) for line in output.splitlines()]
        evidence = {(r['case'], r['law']): r['evidence'] for r in rows}
        self.assertEqual(evidence['f64', 'Eq.reflexivity'], 'unsupported')
        self.assertEqual(evidence['f64', 'PartialOrd.reversal'], 'sampled_pass')
        self.assertEqual(evidence['ConstantHash', 'Eq+Hash.same_seed'], 'sampled_pass')
        self.assertEqual(evidence['i64', 'Ord.transitivity'], 'sampled_pass')
        failures = [r for r in rows if r['evidence'] == 'counterexample_found']
        self.assertEqual(len(failures), 6)
        self.assertEqual(evidence['PartialCycle', 'Ord.transitivity'], 'unsupported')
        self.assertEqual(evidence['PartialCycle', 'PartialOrd.transitivity'], 'counterexample_found')
        standalone = os.environ.copy()
        for key in laws.REPLAY_ENV:
            standalone.pop(key, None)
        for row in failures:
            with self.subTest(case=row['case'], law=row['law']):
                if row['case'] == 'PartialCycle':
                    self.assertEqual(row['witness'], [0, 1, 2])
                self.assertNotEqual(row['initial'], row['witness'])
                args = shlex.split(row['replay'])
                if 'KOVA_RT_LIB' in os.environ:
                    self.assertIn('KOVA_RT_LIB=' + os.environ['KOVA_RT_LIB'], args)
                result = json.loads(subprocess.check_output(args, env=standalone, text=True))
                self.assertEqual(result['checked'], 1)
                for key in ('case', 'law', 'seed', 'domain', 'witness', 'evidence'):
                    self.assertEqual(result[key], row[key])


if __name__ == '__main__':
    unittest.main()
