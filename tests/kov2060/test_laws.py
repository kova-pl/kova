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


def replay_args(args, env):
    if sys.platform != "win32":
        return args, env
    # Windows has no env(1). Apply the emitted assignments before CreateProcess.
    assert args[0] == "env"
    env = env.copy()
    i = 1
    while args[i].partition("=")[0] in laws.REPLAY_ENV:
        key, value = args[i].split("=", 1)
        env[key] = value
        i += 1
    return args[i:], env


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
        output = subprocess.check_output(command, encoding="utf-8")
        self.assertEqual(output, subprocess.check_output(command, encoding="utf-8"))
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
        version = subprocess.check_output([os.environ['KOVA_BIN'], '--version'], encoding="utf-8").strip()
        self.assertTrue(version)
        standalone = os.environ.copy()
        for key in laws.REPLAY_ENV:
            standalone.pop(key, None)
        for row in failures:
            with self.subTest(case=row['case'], law=row['law']):
                self.assertEqual(row['compiler_version'], version)
                obs = row['observations']
                if row['case'] == 'InconsistentHash':
                    self.assertTrue(obs['ab']['eq'])
                    self.assertFalse(obs['ab']['same_hash'])
                    self.assertNotEqual(obs['ab']['hash_a'], obs['ab']['hash_b'])
                if row['case'] == 'PartialCycle':
                    self.assertEqual([obs[k]['partial'] for k in ('ab', 'bc', 'ac')], [-1, -1, 1])
                    self.assertNotIn('order', obs['ab'])
                    self.assertEqual(row['witness'], [0, 1, 2])
                self.assertNotEqual(row['initial'], row['witness'])
                rank = 0
                for value in row['witness']:
                    rank = rank * len(row['domain']) + row['domain'].index(value)
                self.assertEqual(row['shrink'], {'steps': 1, 'candidates_tried': rank + 1})
                args = shlex.split(row['replay'])
                if 'KOVA_RT_LIB' in os.environ:
                    self.assertIn('KOVA_RT_LIB=' + os.environ['KOVA_RT_LIB'], args)
                argv, env = replay_args(args, standalone)
                result = json.loads(subprocess.check_output(argv, env=env, encoding="utf-8"))
                self.assertEqual(result['checked'], 1)
                self.assertEqual(result, dict(row, checked=1))

    def test_reject_mismatched_evidence(self):
        command = [sys.executable, '-B', HERE / 'laws.py', os.environ['KOVA_BIN']]
        rows = subprocess.check_output(command, encoding="utf-8").splitlines()
        row = next(r for r in map(json.loads, rows) if r['evidence'] == 'counterexample_found')
        args = shlex.split(row['replay'])
        index = args.index('--verify') + 1
        original = json.loads(args[index])
        for key in ('observations', 'compiler_version', 'shrink'):
            with self.subTest(key=key):
                args[index] = json.dumps({**original, key: None})
                argv, env = replay_args(args, os.environ)
                result = subprocess.run(argv, env=env, capture_output=True, encoding="utf-8")
                self.assertEqual(result.returncode, 1)
                self.assertIn('counterexample evidence mismatch', result.stderr)


if __name__ == '__main__':
    unittest.main()
